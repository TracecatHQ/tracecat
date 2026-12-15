"""Per-route named provider key budget enforcement and attribution tests."""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import httpx
import orjson
import pytest
import sqlalchemy as sa

from tests.unit.agent_budget_fixtures import seed_budget_tenant
from tracecat.agent.sandbox.llm_proxy import (
    LLMRoute,
    LLMRoutingPlan,
    LLMSocketProxy,
)
from tracecat.agent.sandbox.llm_usage_meter import LLMUsageRecorder
from tracecat.agent.usage import budget as budget_mod
from tracecat.agent.usage.budget import BudgetedAgent, RunBudget, build_run_budget
from tracecat.agent.usage.budget_service import load_run_budget
from tracecat.agent.usage.enums import (
    AgentBudgetAuthorLevel,
    AgentBudgetPeriod,
    AgentBudgetScope,
)
from tracecat.agent.usage.rollup import drain_usage_outbox
from tracecat.agent.usage.types import (
    AgentPresetVersionRef,
    BudgetCap,
    BudgetScopes,
    LLMUsage,
    LLMUsageAttribution,
    ModelPrice,
    TokenRates,
)
from tracecat.db.models import (
    AgentBudget,
    AgentPreset,
    AgentProviderKey,
    AgentProviderKeyBinding,
    AgentUsageCounter,
    AgentUsageEvent,
)

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@asynccontextmanager
async def _running_proxy(
    *,
    handler: Callable[[httpx.Request], httpx.Response],
    routing_plan: LLMRoutingPlan,
    run_budget: RunBudget,
    usage_recorder: LLMUsageRecorder,
) -> AsyncIterator[httpx.AsyncClient]:
    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with tempfile.TemporaryDirectory(prefix="llm-cred-", dir="/tmp") as sock_dir:
        socket_path = Path(sock_dir) / "llm.sock"
        proxy = LLMSocketProxy(
            socket_path=socket_path,
            routing_plan=routing_plan,
            usage_recorder=usage_recorder,
            run_budget=run_budget,
        )
        try:
            await proxy.start()
            proxy._client = upstream_client
            proxy._direct_client = upstream_client
            transport = httpx.AsyncHTTPTransport(uds=str(socket_path))
            async with httpx.AsyncClient(transport=transport) as client:
                yield client
        finally:
            await proxy.stop()
            await upstream_client.aclose()


def test_subagent_with_no_bound_key_is_not_charged_to_root_key_usd_cap() -> None:
    """An unbound subagent (priced or unpriced) never inherits the root key's cap."""
    key_a = uuid.uuid4()
    root_cid = uuid.uuid4()
    sub_priced_cid = uuid.uuid4()
    rates = TokenRates(
        input_cost_per_token=0.001,
        output_cost_per_token=0.001,
        cache_read_input_token_cost=0.0,
        cache_creation_input_token_cost=0.0,
    )
    caps = [
        BudgetCap(
            unit="usd",
            cap=Decimal("1.00"),
            spent=Decimal("0"),
            credential_id=key_a,
        )
    ]
    agents = {
        "root": BudgetedAgent("root", root_cid),
        "sub-priced": BudgetedAgent("sub-priced", sub_priced_cid),
        "sub-unpriced": BudgetedAgent("sub-unpriced", None),
    }
    prices = {
        root_cid: ModelPrice(model_provider="anthropic", rates=rates),
        sub_priced_cid: ModelPrice(model_provider="openai", rates=rates),
    }

    # Root is bound to key A; both subagents have no bound key (None).
    budget = build_run_budget(
        caps,
        root_model="root",
        agents=agents,
        prices=prices,
        credential_by_model={"root": key_a, "sub-priced": None, "sub-unpriced": None},
    )
    assert budget is not None

    # Unpriced unbound subagent passed build and must also pass check_can_call.
    budget.check_can_call("sub-unpriced")
    budget.record("sub-unpriced", LLMUsage(input_tokens=5000, output_tokens=5000))

    # Priced unbound subagent spend ($10.00 >> $1.00 cap on key A) must NOT fill key A.
    budget.check_can_call("sub-priced")
    budget.record("sub-priced", LLMUsage(input_tokens=5000, output_tokens=5000))
    assert budget.is_soft_exhausted is False
    assert "$0.000 of $1.00 used" in budget.status()
    budget.check_can_call("root")

    # Root spend ($1.20 > $1.10 hard cap) exhausts key A, while unbound subagents stay unaffected.
    budget.record("root", LLMUsage(input_tokens=600, output_tokens=600))
    assert budget.is_soft_exhausted is True
    with pytest.raises(Exception, match="USD budget exhausted"):
        budget.check_can_call("root")
    budget.check_can_call("sub-priced")
    budget.check_can_call("sub-unpriced")


async def test_passthrough_subagent_uses_own_credential_budget_and_attributes_usage_to_key_b(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Root on key A and passthrough subagent on key B enforce and charge each key separately."""
    del db
    async with seed_budget_tenant(monkeypatch, preset_on_root=True) as tenant:
        key_a_id = uuid.uuid4()
        key_b_id = uuid.uuid4()
        subagent_preset_id = uuid.uuid4()
        subagent_version_id = uuid.uuid4()

        async with tenant.sessions() as session:
            session.add_all(
                [
                    AgentPreset(
                        id=subagent_preset_id,
                        workspace_id=tenant.ws1_id,
                        name="Subagent B",
                        slug="subagent-b",
                        model_name="sub-model",
                        model_provider="ollama",
                        instructions="sub",
                    ),
                    AgentProviderKey(
                        id=key_a_id,
                        organization_id=tenant.org_id,
                        provider="ollama",
                        name="key-a",
                        encrypted_keys=b"enc-a",
                    ),
                    AgentProviderKey(
                        id=key_b_id,
                        organization_id=tenant.org_id,
                        provider="ollama",
                        name="key-b",
                        encrypted_keys=b"enc-b",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    AgentProviderKeyBinding(
                        organization_id=tenant.org_id,
                        workspace_id=tenant.ws1_id,
                        provider="ollama",
                        preset_id=tenant.preset_id,
                        key_id=key_a_id,
                    ),
                    AgentProviderKeyBinding(
                        organization_id=tenant.org_id,
                        workspace_id=tenant.ws1_id,
                        provider="ollama",
                        preset_id=subagent_preset_id,
                        key_id=key_b_id,
                    ),
                    AgentBudget(
                        organization_id=tenant.org_id,
                        workspace_id=None,
                        scope_type=AgentBudgetScope.CREDENTIAL.value,
                        scope_id=key_a_id,
                        period=AgentBudgetPeriod.MONTHLY.value,
                        author_level=AgentBudgetAuthorLevel.ORG.value,
                        cap_tokens=1000,
                        enabled=True,
                    ),
                    AgentBudget(
                        organization_id=tenant.org_id,
                        workspace_id=None,
                        scope_type=AgentBudgetScope.CREDENTIAL.value,
                        scope_id=key_b_id,
                        period=AgentBudgetPeriod.MONTHLY.value,
                        author_level=AgentBudgetAuthorLevel.ORG.value,
                        cap_tokens=100,
                        enabled=True,
                    ),
                ]
            )
            await session.commit()

        root_model = "ollama/root-model"
        sub_model = "subagent::sub-b::ollama/sub-model"
        scopes = BudgetScopes.resolve(
            organization_id=tenant.org_id,
            workspace_id=tenant.ws1_id,
            session_id=tenant.root_session_id,
            root_preset_id=tenant.preset_id,
        )
        run_budget = await load_run_budget(
            role=tenant.ws_editor,
            scopes=scopes,
            root_model=root_model,
            agents={
                root_model: BudgetedAgent(
                    name="root-model",
                    catalog_id=None,
                ),
                sub_model: BudgetedAgent(
                    name="sub-b (sub-model)",
                    catalog_id=None,
                ),
            },
            materialized_credentials={
                root_model: key_a_id,
                sub_model: key_b_id,
            },
            allow_empty=True,
        )
        assert run_budget is not None
        assert run_budget.has_caps

        upstream_models: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            payload = orjson.loads(request.content)
            model = payload["model"]
            upstream_models.append(model)
            # 120 tokens exceeds key B's 100 * 1.10 = 110 hard cap.
            usage = (
                {"input_tokens": 80, "output_tokens": 40}
                if model == "sub-model"
                else {"input_tokens": 50, "output_tokens": 50}
            )
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=orjson.dumps(
                    {
                        "id": f"msg_{len(upstream_models)}",
                        "type": "message",
                        "usage": usage,
                    }
                ),
            )

        plan = LLMRoutingPlan(
            managed_route=LLMRoute(
                base_url="http://managed.test",
                model_provider="ollama",
                mode="managed",
            ),
            direct_routes={
                root_model: LLMRoute(
                    base_url="http://upstream.test",
                    model_provider="ollama",
                    upstream_model_name="root-model",
                    mode="direct",
                    preset_id=tenant.preset_id,
                    credential_id=key_a_id,
                    authorization="Bearer key-a",
                ),
                sub_model: LLMRoute(
                    base_url="http://upstream.test",
                    model_provider="ollama",
                    upstream_model_name="sub-model",
                    mode="direct",
                    preset_id=subagent_preset_id,
                    credential_id=key_b_id,
                    authorization="Bearer key-b",
                ),
            },
        )
        recorder = LLMUsageRecorder(
            LLMUsageAttribution(
                session_id=tenant.root_session_id,
                workspace_id=tenant.ws1_id,
                organization_id=tenant.org_id,
                agent_preset_id=tenant.preset_id,
                root_session_id=tenant.root_session_id,
                root_preset_id=tenant.preset_id,
            ),
            subagent_presets={
                sub_model: AgentPresetVersionRef(
                    preset_id=subagent_preset_id,
                    preset_version_id=subagent_version_id,
                )
            },
        )

        async with _running_proxy(
            handler=_handler,
            routing_plan=plan,
            run_budget=run_budget,
            usage_recorder=recorder,
        ) as client:
            # 1) Subagent call on key B succeeds and spends 120 tokens (> 110 hard cap).
            r1 = await client.post(
                "http://llm/v1/messages",
                json={"model": sub_model, "messages": []},
            )
            assert r1.status_code == 200

            # 2) Second subagent call on key B is blocked by key B's exhausted cap.
            r2 = await client.post(
                "http://llm/v1/messages",
                json={"model": sub_model, "messages": []},
            )
            assert r2.status_code == 429
            assert r2.json()["error"]["type"] == "budget_exceeded"

            # 3) Roll up key B's spend into durable counters, then rebind subagent B
            #    to a different key mid-run: refresh keeps the fixed materialized key B cap.
            await recorder.drain()
            await drain_usage_outbox()
            key_c_id = uuid.uuid4()
            async with tenant.sessions() as session:
                session.add(
                    AgentProviderKey(
                        id=key_c_id,
                        organization_id=tenant.org_id,
                        provider="ollama",
                        name="key-c",
                        encrypted_keys=b"enc-c",
                    )
                )
                await session.flush()
                await session.execute(
                    sa.update(AgentProviderKeyBinding)
                    .where(
                        AgentProviderKeyBinding.organization_id == tenant.org_id,
                        AgentProviderKeyBinding.preset_id == subagent_preset_id,
                    )
                    .values(key_id=key_c_id)
                )
                await session.commit()
            monkeypatch.setattr(
                budget_mod, "DEFAULT_SHARED_BUDGET_REFRESH_SECONDS", 0.0
            )
            r2_after_rebind = await client.post(
                "http://llm/v1/messages",
                json={"model": sub_model, "messages": []},
            )
            assert r2_after_rebind.status_code == 429
            assert r2_after_rebind.json()["error"]["type"] == "budget_exceeded"

            # 4) Root call on key A is NOT blocked and key A's local budget did not count key B.
            assert run_budget.is_soft_exhausted is False
            assert "0 of 1,000 tokens used" in run_budget.status()
            r3 = await client.post(
                "http://llm/v1/messages",
                json={"model": root_model, "messages": []},
            )
            assert r3.status_code == 200
            assert "100 of 1,000 tokens used" in run_budget.status()

        assert upstream_models == ["sub-model", "root-model"]
        await recorder.drain()
        await drain_usage_outbox()

        async with tenant.sessions() as session:
            events = (
                await session.scalars(
                    sa.select(AgentUsageEvent)
                    .where(AgentUsageEvent.organization_id == tenant.org_id)
                    .order_by(AgentUsageEvent.model_name.asc())
                )
            ).all()
            assert [(e.model_name, e.credential_id) for e in events] == [
                ("root-model", key_a_id),
                ("sub-model", key_b_id),
            ]
            counters = {
                c.scope_id: (c.input_tokens, c.output_tokens, c.call_count)
                for c in (
                    await session.scalars(
                        sa.select(AgentUsageCounter).where(
                            AgentUsageCounter.organization_id == tenant.org_id,
                            AgentUsageCounter.scope_type
                            == AgentBudgetScope.CREDENTIAL.value,
                        )
                    )
                ).all()
            }
            assert counters == {
                key_a_id: (50, 50, 1),
                key_b_id: (80, 40, 1),
            }


async def test_managed_route_rebind_not_overblocked_by_old_key_while_direct_route_stays_pinned(
    db: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed routes leave credential enforcement to the gateway, while direct routes keep their materialized key cap.

    When a managed preset is rebound from key A to key B mid-activity and key A
    exhausts its budget elsewhere, the local ``RunBudget`` must not over-block
    the managed route on A or count its spend toward A. A direct passthrough
    subagent in the same run still pins and enforces its materialized key C.
    """
    del db
    async with seed_budget_tenant(monkeypatch, preset_on_root=True) as tenant:
        key_a_id = uuid.uuid4()
        key_b_id = uuid.uuid4()
        key_c_id = uuid.uuid4()
        subagent_preset_id = uuid.uuid4()
        async with tenant.sessions() as session:
            session.add_all(
                [
                    AgentPreset(
                        id=subagent_preset_id,
                        workspace_id=tenant.ws1_id,
                        name="Subagent Direct C",
                        slug=f"sub-direct-c-{subagent_preset_id.hex[:8]}",
                        model_name="sub-c",
                        model_provider="ollama",
                        instructions="sub",
                    ),
                    AgentProviderKey(
                        id=key_a_id,
                        organization_id=tenant.org_id,
                        provider="openai",
                        name="key-a",
                        encrypted_keys=b"enc-a",
                    ),
                    AgentProviderKey(
                        id=key_b_id,
                        organization_id=tenant.org_id,
                        provider="openai",
                        name="key-b",
                        encrypted_keys=b"enc-b",
                    ),
                    AgentProviderKey(
                        id=key_c_id,
                        organization_id=tenant.org_id,
                        provider="ollama",
                        name="key-c",
                        encrypted_keys=b"enc-c",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    AgentProviderKeyBinding(
                        organization_id=tenant.org_id,
                        workspace_id=tenant.ws1_id,
                        provider="openai",
                        preset_id=tenant.preset_id,
                        key_id=key_a_id,
                    ),
                    AgentProviderKeyBinding(
                        organization_id=tenant.org_id,
                        workspace_id=tenant.ws1_id,
                        provider="ollama",
                        preset_id=subagent_preset_id,
                        key_id=key_c_id,
                    ),
                    # Workspace cap keeps RunBudget active for the run.
                    AgentBudget(
                        organization_id=tenant.org_id,
                        workspace_id=tenant.ws1_id,
                        scope_type=AgentBudgetScope.WORKSPACE.value,
                        scope_id=tenant.ws1_id,
                        period=AgentBudgetPeriod.MONTHLY.value,
                        author_level=AgentBudgetAuthorLevel.ORG.value,
                        cap_tokens=10_000,
                        enabled=True,
                    ),
                    # Key A (managed root's initial binding) is already exhausted.
                    AgentBudget(
                        organization_id=tenant.org_id,
                        workspace_id=None,
                        scope_type=AgentBudgetScope.CREDENTIAL.value,
                        scope_id=key_a_id,
                        period=AgentBudgetPeriod.MONTHLY.value,
                        author_level=AgentBudgetAuthorLevel.ORG.value,
                        cap_tokens=100,
                        enabled=True,
                    ),
                    AgentUsageCounter(
                        organization_id=tenant.org_id,
                        workspace_id=None,
                        scope_type=AgentBudgetScope.CREDENTIAL.value,
                        scope_id=key_a_id,
                        period_start=sa.func.date_trunc(
                            "month", sa.text("now() AT TIME ZONE 'UTC'")
                        ).cast(sa.Date),
                        input_tokens=100,
                        output_tokens=20,
                        cost_usd=Decimal(0),
                        call_count=1,
                    ),
                    # Key C (direct subagent's materialized binding) has its own cap.
                    AgentBudget(
                        organization_id=tenant.org_id,
                        workspace_id=None,
                        scope_type=AgentBudgetScope.CREDENTIAL.value,
                        scope_id=key_c_id,
                        period=AgentBudgetPeriod.MONTHLY.value,
                        author_level=AgentBudgetAuthorLevel.ORG.value,
                        cap_tokens=100,
                        enabled=True,
                    ),
                ]
            )
            await session.commit()

        root_model = "openai/gpt-5"
        direct_sub_model = "subagent::sub-c::ollama/sub-c"
        scopes = BudgetScopes.resolve(
            organization_id=tenant.org_id,
            workspace_id=tenant.ws1_id,
            session_id=tenant.root_session_id,
            root_preset_id=tenant.preset_id,
        )
        run_budget = await load_run_budget(
            role=tenant.ws_editor,
            scopes=scopes,
            root_model=root_model,
            agents={
                root_model: BudgetedAgent(name="gpt-5", catalog_id=None),
                direct_sub_model: BudgetedAgent(name="sub-c (sub-c)", catalog_id=None),
            },
            # Only the direct subagent route is materialized with a fixed key.
            materialized_credentials={direct_sub_model: key_c_id},
            allow_empty=True,
        )
        assert run_budget is not None
        assert run_budget.has_caps

        # Rebind the managed root preset from key A -> key B mid-activity.
        async with tenant.sessions() as session:
            await session.execute(
                sa.update(AgentProviderKeyBinding)
                .where(
                    AgentProviderKeyBinding.organization_id == tenant.org_id,
                    AgentProviderKeyBinding.preset_id == tenant.preset_id,
                )
                .values(key_id=key_b_id)
            )
            await session.commit()

        monkeypatch.setattr(budget_mod, "DEFAULT_SHARED_BUDGET_REFRESH_SECONDS", 0.0)
        await run_budget.refresh_if_stale()

        # Managed root is NOT over-blocked by exhausted key A (gateway enforces B per call).
        run_budget.check_can_call(root_model)
        run_budget.record(root_model, LLMUsage(input_tokens=60, output_tokens=60))
        assert "120 of 10,000 tokens used" in run_budget.status()
        assert run_budget.is_soft_exhausted is False

        # Direct subagent still enforces its materialized key C cap (100 * 1.10 = 110 hard).
        run_budget.check_can_call(direct_sub_model)
        run_budget.record(direct_sub_model, LLMUsage(input_tokens=80, output_tokens=40))
        with pytest.raises(
            budget_mod.AgentBudgetExceededError, match="LLM token budget exhausted"
        ):
            run_budget.check_can_call(direct_sub_model)
        # Managed root still proceeds after direct subagent's key C exhausts.
        run_budget.check_can_call(root_model)


async def test_managed_lightweight_completion_unnamed_gateway_credential_ignores_exhausted_bound_key(
    db: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the gateway resolves an unnamed credential (key_id=None) for a managed lightweight completion, an exhausted bound key A is neither checked nor charged."""
    del db
    from typing import cast
    from unittest.mock import AsyncMock

    from litellm.caching.caching import DualCache
    from starlette.requests import Request

    from tracecat.agent import gateway
    from tracecat.agent.gateway import (
        TracecatCallbackHandler,
        _CachedProviderCredentials,
        user_api_key_auth,
    )
    from tracecat.agent.llm import ResolvedCompletionTarget, complete_with_target

    async with seed_budget_tenant(monkeypatch, preset_on_root=True) as tenant:
        key_a_id = uuid.uuid4()
        async with tenant.sessions() as session:
            session.add(
                AgentProviderKey(
                    id=key_a_id,
                    organization_id=tenant.org_id,
                    provider="openai",
                    name="key-a",
                    encrypted_keys=b"enc-a",
                )
            )
            await session.flush()
            session.add_all(
                [
                    AgentProviderKeyBinding(
                        organization_id=tenant.org_id,
                        workspace_id=tenant.ws1_id,
                        provider="openai",
                        preset_id=None,
                        key_id=key_a_id,
                    ),
                    AgentBudget(
                        organization_id=tenant.org_id,
                        workspace_id=None,
                        scope_type=AgentBudgetScope.CREDENTIAL.value,
                        scope_id=key_a_id,
                        period=AgentBudgetPeriod.MONTHLY.value,
                        author_level=AgentBudgetAuthorLevel.ORG.value,
                        cap_tokens=100,
                        enabled=True,
                    ),
                    AgentUsageCounter(
                        organization_id=tenant.org_id,
                        workspace_id=None,
                        scope_type=AgentBudgetScope.CREDENTIAL.value,
                        scope_id=key_a_id,
                        period_start=sa.func.date_trunc(
                            "month", sa.text("now() AT TIME ZONE 'UTC'")
                        ).cast(sa.Date),
                        input_tokens=100,
                        output_tokens=20,
                        cost_usd=Decimal(0),
                        call_count=1,
                    ),
                ]
            )
            await session.commit()

        captured_tokens: list[str] = []

        async def _fake_litellm(*, token: str, **_: object) -> str:
            captured_tokens.append(token)
            return "Synthetic title"

        monkeypatch.setattr("tracecat.agent.llm._call_litellm", _fake_litellm)
        monkeypatch.setattr(
            "tracecat.agent.gateway._get_cached_provider_credentials",
            AsyncMock(
                return_value=_CachedProviderCredentials(
                    values={"OPENAI_API_KEY": "org-default-unnamed"},
                    key_id=None,
                )
            ),
        )
        await gateway._org_has_budget_cache.clear()

        # Managed lightweight completion whose target was resolved with key A.
        result = await complete_with_target(
            target=ResolvedCompletionTarget(
                model_name="gpt-5-mini",
                model_provider="openai",
                catalog_id=None,
                passthrough=False,
                credential_id=key_a_id,
            ),
            role=tenant.ws_editor,
            agent_session_id=tenant.root_session_id,
            system_prompt="sys",
            prompt="hi",
        )
        assert result == "Synthetic title"
        assert len(captured_tokens) == 1

        req = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/chat/completions",
                "headers": [],
            }
        )
        auth = await user_api_key_auth(request=req, api_key=captured_tokens[0])
        assert "credential_id" not in (auth.metadata.get("usage") or {})

        # Gateway resolves an unnamed credential (key_id=None): exhausted key A must NOT block it.
        handler = TracecatCallbackHandler()
        data = await handler.async_pre_call_hook(
            user_api_key_dict=auth,
            cache=cast(DualCache, object()),
            data={"model": "openai/gpt-5-mini"},
            call_type="completion",
        )
        assert isinstance(data, dict)
        usage_route = data["metadata"][gateway._USAGE_ROUTE_METADATA_KEY]
        assert usage_route["credential_id"] is None

        # Recording usage must write credential_id=None and leave key A's counter unchanged.
        await handler.async_log_success_event(
            kwargs={
                "litellm_params": {
                    "metadata": {
                        "user_api_key_metadata": auth.metadata,
                        gateway._USAGE_ROUTE_METADATA_KEY: usage_route,
                    }
                },
                "standard_logging_object": {
                    "metadata": {
                        "usage_object": {
                            "prompt_tokens": 30,
                            "completion_tokens": 20,
                            "total_tokens": 50,
                        }
                    }
                },
            },
            response_obj=None,
            start_time=None,
            end_time=None,
        )
        await drain_usage_outbox()

        async with tenant.sessions() as session:
            event = await session.scalar(
                sa.select(AgentUsageEvent).where(
                    AgentUsageEvent.organization_id == tenant.org_id,
                    AgentUsageEvent.session_id == tenant.root_session_id,
                )
            )
            assert event is not None
            assert event.credential_id is None
            counter_a = await session.scalar(
                sa.select(AgentUsageCounter).where(
                    AgentUsageCounter.organization_id == tenant.org_id,
                    AgentUsageCounter.scope_type == AgentBudgetScope.CREDENTIAL.value,
                    AgentUsageCounter.scope_id == key_a_id,
                )
            )
            assert counter_a is not None
            assert (
                counter_a.input_tokens,
                counter_a.output_tokens,
                counter_a.call_count,
            ) == (100, 20, 1)
