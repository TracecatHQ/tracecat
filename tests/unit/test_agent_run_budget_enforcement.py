"""RunBudget tracking, clamping, reservations, proxy hard stops, and Claude hooks."""

from __future__ import annotations

import importlib
import tempfile
import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import orjson
import pytest
from claude_agent_sdk.types import HookContext, HookInput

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
from tracecat.agent.runtime.claude_code import broker as broker_mod
from tracecat.agent.runtime.claude_code.broker import (
    ClaudeRuntimeBroker,
    ClaudeTurnRequest,
)
from tracecat.agent.runtime.claude_code.runtime import ClaudeAgentRuntime
from tracecat.agent.sandbox.llm_proxy import (
    LLMProxyError,
    LLMRoute,
    LLMRoutingPlan,
    LLMSocketProxy,
)
from tracecat.agent.usage.budget import (
    RUN_BUDGET_SYSTEM_PROMPT,
    SOFT_BUDGET_EXHAUSTED_MESSAGE,
    BudgetedAgent,
    RunBudget,
    build_run_budget,
)
from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
from tracecat.agent.usage.types import (
    LLMUsage,
    ModelPrice,
    ResolvedScopeBudget,
    TokenRates,
)
from tracecat.auth.types import Role
from tracecat.identifiers import OrganizationID, WorkspaceID
from tracecat.runtime.errors import RetryDisposition, RuntimeErrorKind

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


_PRICE = ModelPrice(
    model_provider="anthropic",
    rates=TokenRates(
        input_cost_per_token=0.0001,
        output_cost_per_token=0.001,
        cache_read_input_token_cost=0.00001,
        cache_creation_input_token_cost=0.0001,
    ),
)


def _usd_scope(
    cap_usd: str,
    *,
    spent_usd: str = "0",
    scope_type: AgentBudgetScope = AgentBudgetScope.SESSION,
    scope_id: uuid.UUID | None = None,
) -> ResolvedScopeBudget:
    return ResolvedScopeBudget(
        scope_type=scope_type,
        scope_id=scope_id or uuid.uuid4(),
        period=AgentBudgetPeriod.CUMULATIVE,
        cap_usd=Decimal(cap_usd),
        cap_tokens=None,
        spent_usd=Decimal(spent_usd),
    )


def _token_scope(
    cap_tokens: int,
    *,
    spent_tokens: int = 0,
    scope_type: AgentBudgetScope = AgentBudgetScope.WORKSPACE,
) -> ResolvedScopeBudget:
    return ResolvedScopeBudget(
        scope_type=scope_type,
        scope_id=uuid.uuid4(),
        period=AgentBudgetPeriod.MONTHLY,
        cap_usd=None,
        cap_tokens=cap_tokens,
        spent_tokens=spent_tokens,
    )


def test_build_run_budget_fails_closed_for_unpriced_usd_but_allows_token_only() -> None:
    """USD budgets reject unpriced models; token-only budgets allow them."""
    cat_id = uuid.uuid4()
    agents = {"claude-test": BudgetedAgent("claude-test", cat_id)}
    unpriced = {cat_id: ModelPrice(model_provider="custom", rates=None)}

    with pytest.raises(AgentModelUnpricedError, match="claude-test"):
        build_run_budget(
            [_usd_scope("1.00")],
            root_model="claude-test",
            agents=agents,
            prices=unpriced,
        )

    token_budget = build_run_budget(
        [_token_scope(10_000)],
        root_model="claude-test",
        agents=agents,
        prices=unpriced,
    )
    assert token_budget is not None
    assert not token_budget.has_usd_cap
    assert token_budget.has_token_cap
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


def test_multi_scope_picks_tightest_and_dual_caps_stop_on_whichever_hits_first() -> (
    None
):
    """Remaining budget reflects the smallest headroom across covering scopes."""
    org_scope = _usd_scope(
        "10.00", spent_usd="9.60", scope_type=AgentBudgetScope.ORGANIZATION
    )
    ws_scope = _usd_scope(
        "5.00", spent_usd="1.00", scope_type=AgentBudgetScope.WORKSPACE
    )
    tok_scope = _token_scope(1000, spent_tokens=900)

    budget = RunBudget(
        [org_scope, ws_scope, tok_scope],
        root_price=_PRICE,
        prices_by_model={"claude-test": _PRICE},
    )
    # Tightest USD scope is org ($9.60/$10.00, $0.40 remaining).
    assert "$0.400 remaining" in budget.status()
    assert "900 of 1,000 tokens used" in budget.status()
    assert not budget.is_soft_exhausted

    # Spending 100 tokens hits the token cap first even though USD remains.
    budget.record("claude-test", LLMUsage(input_tokens=100, output_tokens=0))
    assert budget.is_soft_exhausted


async def test_periodic_refresh_merges_concurrent_spend_without_double_counting() -> (
    None
):
    """Shared counter refresh incorporates other runs' spend monotonically."""
    scope_id = uuid.uuid4()
    db_spent = Decimal("1.00")

    async def refresh() -> list[ResolvedScopeBudget]:
        return [
            _usd_scope(
                "5.00",
                spent_usd=str(db_spent),
                scope_type=AgentBudgetScope.ORGANIZATION,
                scope_id=scope_id,
            )
        ]

    budget = RunBudget(
        [
            _usd_scope(
                "5.00",
                spent_usd="1.00",
                scope_type=AgentBudgetScope.ORGANIZATION,
                scope_id=scope_id,
            )
        ],
        root_price=_PRICE,
        prices_by_model={"claude-test": _PRICE},
        refresh=refresh,
        refresh_interval_seconds=0.0,
    )
    # Local run spends $0.10 (100 output tokens * $0.001).
    budget.record("claude-test", LLMUsage(output_tokens=100))
    assert budget.spent_usd == Decimal("1.10")

    # Even if DB hasn't committed our $0.10 yet, refresh never goes backward.
    await budget.refresh_if_stale()
    assert budget.spent_usd == Decimal("1.10")

    # Another run commits $0.50 on top of our committed $0.10 -> DB now shows $1.60.
    db_spent = Decimal("1.60")
    await budget.refresh_if_stale()
    assert budget.spent_usd == Decimal("1.60")

    # Subsequent local call ($0.05) adds cleanly on top of $1.60 -> $1.65.
    budget.record("claude-test", LLMUsage(output_tokens=50))
    assert budget.spent_usd == Decimal("1.65")


def test_clamping_max_tokens_and_thinking_and_in_flight_reservations() -> None:
    """Proxy clamps max_tokens and thinking to fit cap+grace and reserves cost while in flight."""
    # Cap $1.00, 10% grace -> hard cap $1.10. Spent $0.50 -> $0.60 hard remaining.
    # Input = 400 bytes -> ~100 tokens * $0.0001 = $0.01 -> $0.59 for output -> 590 output tokens.
    budget = RunBudget.for_single_usd_cap(
        Decimal("1.00"),
        root_price=_PRICE,
        prices_by_model={"claude-test": _PRICE},
        initial_spent_usd=Decimal("0.50"),
        grace_ratio=Decimal("0.10"),
    )
    payload = {
        "model": "claude-test",
        "max_tokens": 4096,
        "thinking": {"type": "enabled", "budget_tokens": 2048},
    }
    res1 = budget.reserve_request(
        request_model="claude-test",
        route_path="/v1/messages",
        data=payload,
        body_bytes=400,
    )
    try:
        assert res1.clamped_data["max_tokens"] == 590
        # 590 is below Anthropic's 1024 minimum thinking budget, so thinking is removed.
        assert "thinking" not in res1.clamped_data
        # A second concurrent request while res1 holds all $0.60 is refused.
        with pytest.raises(AgentBudgetExceededError):
            budget.reserve_request(
                request_model="claude-test",
                route_path="/v1/messages",
                data=payload,
                body_bytes=400,
            )
    finally:
        res1.release()

    # After release (e.g. failed call), full headroom is restored.
    res2 = budget.reserve_request(
        request_model="claude-test",
        route_path="/v1/messages",
        data={"model": "claude-test", "max_tokens": 100},
        body_bytes=400,
    )
    assert res2.clamped_data["max_tokens"] == 100
    res2.release()

    # When clamped max_tokens >= 2048, thinking.budget_tokens is clamped instead of removed.
    larger_budget = RunBudget.for_single_usd_cap(
        Decimal("3.00"),
        root_price=_PRICE,
        prices_by_model={"claude-test": _PRICE},
        initial_spent_usd=Decimal("1.00"),
        grace_ratio=Decimal("0.10"),
    )
    # Hard remaining = $3.30 - $1.00 = $2.30; input $0.01 -> $2.29 -> 2290 output tokens.
    res3 = larger_budget.reserve_request(
        request_model="claude-test",
        route_path="/v1/messages",
        data={
            "model": "claude-test",
            "max_tokens": 8192,
            "thinking": {"type": "enabled", "budget_tokens": 4000},
        },
        body_bytes=400,
    )
    assert res3.clamped_data["max_tokens"] == 2290
    assert res3.clamped_data["thinking"]["budget_tokens"] == 2290 - 512
    res3.release()


@pytest.mark.parametrize("route_is_direct", [False, True])
async def test_proxy_clamps_meters_and_hard_refuses_without_rate_limit_retry(
    route_is_direct: bool,
) -> None:
    """Both managed and direct routes clamp, meter, and refuse past cap+grace with 429 budget_exceeded."""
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

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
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
    budget = RunBudget.for_single_usd_cap(
        Decimal("0.50"),
        root_price=_PRICE,
        prices_by_model={"claude-test": _PRICE},
        grace_ratio=Decimal("0.10"),
    )
    with tempfile.TemporaryDirectory(prefix="llm-bud-", dir="/tmp") as sock_dir:
        socket_path = Path(sock_dir) / "llm.sock"
        proxy = LLMSocketProxy(
            socket_path=socket_path,
            routing_plan=plan,
            on_error=errors.append,
            rewrite_tool_use=False,
            run_budget=budget,
        )
        await proxy.start()
        # Swap the proxy's client with our mock transport.
        if route_is_direct:
            proxy._direct_client = client
        else:
            assert proxy._client is not None
            await proxy._client.aclose()
            proxy._client = client

        try:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(socket_path))
            ) as uds_client:
                # First call succeeds, clamps max_tokens, and meters $0.56.
                resp1 = await uds_client.post(
                    "http://localhost/v1/messages",
                    json={"model": "claude-test", "max_tokens": 10000, "messages": []},
                )
                assert resp1.status_code == 200
                assert len(seen_bodies) == 1
                assert seen_bodies[0]["max_tokens"] < 10000
                assert budget.spent_usd == Decimal("0.56")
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
                    errors[0].classification.kind
                    is RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED
                )
                assert (
                    errors[0].classification.retry_disposition
                    is RetryDisposition.NON_RETRYABLE
                )
        finally:
            await proxy.stop()
            await client.aclose()


async def test_claude_runtime_hooks_soft_stop_and_post_tool_context() -> None:
    """ClaudeAgentRuntime shows budget in PostToolUse/Failure and denies tools at 100%."""
    budget = RunBudget.for_single_usd_cap(
        Decimal("1.00"),
        root_price=_PRICE,
        prices_by_model={"claude-test": _PRICE},
    )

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

    # PostToolUse returns empty for unbudgeted run.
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

    # PreToolUse allows while under 100%.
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

    # PostToolUseFailure also renders wrap directive when newly due.
    fail_input = cast(
        HookInput, {"hook_event_name": "PostToolUseFailure", "tool_name": "Read"}
    )
    fail_out = cast(
        dict[str, Any],
        await runtime._post_tool_use_hook(fail_input, "t6", cast(HookContext, {})),
    )
    assert fail_out["hookSpecificOutput"]["hookEventName"] == "PostToolUseFailure"
    assert "nearly spent" in fail_out["hookSpecificOutput"]["additionalContext"]

    # Verify _build_options injects RUN_BUDGET_SYSTEM_PROMPT when budgeted and omits it otherwise.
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

    unbudgeted_runtime = ClaudeAgentRuntime(
        event_writer=cast(Any, object()),
        transport_factory=cast(Any, lambda _opts: object()),
        run_budget=None,
    )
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


def test_reserve_request_injects_default_output_limit_when_omitted() -> None:
    """Omitting max_tokens/max_output_tokens injects the reserved default limit."""
    budget = RunBudget.for_single_usd_cap(
        Decimal("100.00"),
        root_price=_PRICE,
        prices_by_model={},
    )
    res_chat = budget.reserve_request(
        request_model="gpt-5",
        route_path="/v1/chat/completions",
        data={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]},
        body_bytes=64,
    )
    assert res_chat.clamped_data["max_tokens"] == 4096
    res_chat.release()

    res_resp = budget.reserve_request(
        request_model="gpt-5",
        route_path="/v1/responses",
        data={"model": "gpt-5", "input": "hi"},
        body_bytes=64,
    )
    assert res_resp.clamped_data["max_output_tokens"] == 4096
    res_resp.release()


async def test_monthly_rollover_resets_baseline_and_empty_refresh_clears_caps() -> None:
    """New UTC month resets prior-month spend; empty refresh removes active caps."""
    org_id = uuid.uuid4()
    jan = date(2026, 1, 1)
    feb = date(2026, 2, 1)
    refresh_responses: list[list[ResolvedScopeBudget]] = [
        [
            ResolvedScopeBudget(
                scope_type=AgentBudgetScope.ORGANIZATION,
                scope_id=org_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_usd=Decimal("1.00"),
                cap_tokens=None,
                spent_usd=Decimal("0.05"),
                spent_tokens=50,
                period_start=feb,
            )
        ],
        [],
    ]

    async def refresh() -> list[ResolvedScopeBudget]:
        return refresh_responses.pop(0)

    budget = RunBudget(
        [
            ResolvedScopeBudget(
                scope_type=AgentBudgetScope.ORGANIZATION,
                scope_id=org_id,
                period=AgentBudgetPeriod.MONTHLY,
                cap_usd=Decimal("1.00"),
                cap_tokens=None,
                spent_usd=Decimal("0.95"),
                spent_tokens=950,
                period_start=jan,
            )
        ],
        root_price=_PRICE,
        prices_by_model={},
        refresh=refresh,
        refresh_interval_seconds=0.0,
    )
    budget.record("claude-test", LLMUsage(output_tokens=100))
    assert budget.is_soft_exhausted

    # Month rollover resets baseline to February's counter spend ($0.05).
    await budget.refresh_if_stale()
    assert budget.spent_usd == Decimal("0.05")
    assert not budget.is_soft_exhausted

    # Removing the last covering budget mid-run clears caps safely.
    await budget.refresh_if_stale()
    assert not budget.has_usd_cap
    assert not budget.has_token_cap
    assert not budget.is_soft_exhausted
    assert not budget.is_hard_exhausted
    assert budget.status() == ""
    assert budget.take_directive() is None
    res = budget.reserve_request(
        request_model="claude-test",
        route_path="/v1/messages",
        data={"model": "claude-test", "messages": []},
        body_bytes=32,
    )
    assert res.clamped_data == {"model": "claude-test", "messages": []}
    res.release()

    runtime = ClaudeAgentRuntime(
        event_writer=cast(Any, object()),
        transport_factory=cast(Any, lambda _opts: object()),
        run_budget=budget,
    )
    runtime._root_message_done.set()
    post_input = cast(
        HookInput, {"hook_event_name": "PostToolUse", "tool_name": "Read"}
    )
    assert (
        await runtime._post_tool_use_hook(post_input, "t-clear", cast(HookContext, {}))
        == {}
    )


async def test_claude_turn_broker_forwards_run_budget_to_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ClaudeTurnBroker passes ClaudeTurnRequest.run_budget into ClaudeAgentRuntime."""
    captured: dict[str, Any] = {}

    class _CapturingRuntime:
        def __init__(self, handler: Any, **kwargs: Any) -> None:
            captured["handler"] = handler
            captured["run_budget"] = kwargs.get("run_budget")

        async def run(self, _payload: RuntimeInitPayload) -> None:
            return None

    monkeypatch.setattr(broker_mod, "ClaudeAgentRuntime", _CapturingRuntime)

    budget = RunBudget.for_single_usd_cap(
        Decimal("2.00"),
        root_price=_PRICE,
        prices_by_model={},
    )
    request = ClaudeTurnRequest(
        init_payload=RuntimeInitPayload(
            session_id=uuid.uuid4(),
            user_prompt="hello",
            config=SandboxAgentConfig(
                model_name="claude-test", model_provider="anthropic"
            ),
            mcp_auth_token="mcp-tok",
            llm_gateway_auth_token="llm-tok",
        ),
        socket_dir=tmp_path,
        llm_socket_path=tmp_path / "llm.sock",
        job_dir=tmp_path,
        enable_internet_access=False,
        run_budget=budget,
    )
    broker = ClaudeRuntimeBroker()
    handler = MagicMock()
    handler.prepare = AsyncMock()
    await broker.run_turn(request, handler=cast(Any, handler))
    assert captured["run_budget"] is budget


@pytest.mark.parametrize(
    ("exc", "expected_match"),
    [
        (AgentBudgetExceededError("hard limit reached"), "hard limit reached"),
        (AgentModelUnpricedError("unpriced model blocked"), "unpriced model blocked"),
    ],
)
async def test_passthrough_run_completion_blocks_before_upstream_call(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    expected_match: str,
) -> None:
    """Passthrough completion maps budget/unpriced failures to LLMCompletionError."""
    from tracecat.agent import llm as llm_mod

    passthrough_mock = AsyncMock()
    monkeypatch.setattr(
        llm_mod,
        "_enforce_direct_completion_budget",
        AsyncMock(side_effect=exc),
    )
    monkeypatch.setattr(llm_mod, "_call_passthrough", passthrough_mock)

    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=OrganizationID(str(uuid.uuid4())),
        workspace_id=WorkspaceID(str(uuid.uuid4())),
        scopes=frozenset({"agent:read"}),
    )
    target = ResolvedCompletionTarget(
        model_name="custom-model",
        model_provider="custom",
        passthrough=True,
        base_url="https://example.test/v1",
        api_key="test-key",
        catalog_id=uuid.uuid4(),
    )
    with pytest.raises(LLMCompletionError, match=expected_match):
        await complete_with_target(
            target=target,
            role=role,
            agent_session_id=uuid.uuid4(),
            system_prompt="sys",
            prompt="hi",
        )
    passthrough_mock.assert_not_awaited()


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
