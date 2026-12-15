"""Two presets bound to different keys each reach the provider with their own key."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import cast
from unittest.mock import AsyncMock, patch

import httpx
import litellm
import pytest
from cryptography.fernet import Fernet
from litellm.caching.dual_cache import DualCache
from litellm.llms.openai.openai import OpenAIChatCompletion
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from tracecat_ee.agent.workflows.durable import AgentWorkflowArgs, DurableAgentWorkflow

from tracecat import config as tracecat_config
from tracecat.agent import gateway
from tracecat.agent.gateway import TracecatCallbackHandler, user_api_key_auth
from tracecat.agent.preset.schemas import AgentPresetCreate
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.provider_key import service as provider_key_service_module
from tracecat.agent.provider_key.schemas import (
    AgentProviderKeyBindingCreate,
    AgentProviderKeyCreate,
)
from tracecat.agent.provider_key.service import AgentProviderKeyService
from tracecat.agent.schemas import RunAgentArgs
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.usage.types import LLMUsageClaim
from tracecat.auth.types import Role
from tracecat.db.models import Workspace

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def isolate(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> list[httpx.Request]:
    """Run every step in the test's transaction and capture what goes upstream."""
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__DB_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__SERVICE_KEY", "synthetic-signing-key-for-tests"
    )

    async def _accept_key(_provider: str, _values: Mapping[str, str]) -> None:
        return None

    monkeypatch.setattr(provider_key_service_module, "check_provider_key", _accept_key)

    @asynccontextmanager
    async def _test_session() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        "tracecat.service.get_async_session_context_manager", _test_session
    )
    monkeypatch.setattr(gateway, "get_async_session_context_manager", _test_session)

    sent: list[httpx.Request] = []

    def _respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            request=request,
            json={
                "id": "chatcmpl-synthetic",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-5",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            },
        )

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(_respond))
    monkeypatch.setattr(
        OpenAIChatCompletion,
        "_get_async_http_client",
        staticmethod(lambda shared_session=None: upstream),
    )
    return sent


def _gateway_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/v1/chat/completions",
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("127.0.0.1", 4000),
            "client": ("127.0.0.1", 12345),
        }
    )


async def _run_and_call_the_model(role: Role, preset_slug: str) -> None:
    """Prepare a durable run of the preset, then send one model call through the gateway."""
    args = AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(), user_prompt="hello", preset_slug=preset_slug
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    workflow = DurableAgentWorkflow(args)
    assert role.workspace_id is not None and role.organization_id is not None
    workflow.workspace_id = role.workspace_id
    workflow.organization_id = role.organization_id

    async def _run_activity(activity_fn, arg, **_kwargs):  # noqa: ANN001, ANN202
        return await activity_fn(arg)

    with patch.object(workflow, "_execute_prep", AsyncMock(side_effect=_run_activity)):
        cfg, _ = await workflow._prepare_agent_run(args)
    workflow._llm_usage_claim = LLMUsageClaim()
    token = workflow._mint_llm_gateway_token(cfg, routes={}, ttl_seconds=None)

    auth = await user_api_key_auth(request=_gateway_request(), api_key=token)
    data = await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=auth,
        cache=cast(DualCache, object()),
        data={"model": cfg.model_name},
        call_type="completion",
    )
    assert isinstance(data, dict)
    await litellm.acompletion(
        **{k: v for k, v in data.items() if k != "metadata"},
        messages=[{"role": "user", "content": "hello"}],
        num_retries=0,
    )


@pytest.mark.anyio
async def test_each_preset_sends_its_own_bound_key_upstream(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_admin_role: Role,
    isolate: list[httpx.Request],
) -> None:
    presets = AgentPresetService(session=session, role=svc_admin_role)
    keys = AgentProviderKeyService(session, role=svc_admin_role)
    slugs: dict[str, str] = {}
    for name in ("alpha", "beta"):
        preset = await presets.create_preset(
            AgentPresetCreate(
                name=f"Preset {name}",
                slug=f"preset-{name}",
                instructions="Answer briefly.",
                model_name="gpt-5",
                model_provider="openai",
            )
        )
        key = await keys.create_key(
            AgentProviderKeyCreate(
                provider="openai",
                name=f"key-{name}",
                credentials={"OPENAI_API_KEY": SecretStr(f"sk-synthetic-{name}")},
            )
        )
        await keys.create_binding(
            AgentProviderKeyBindingCreate(
                key_id=key.id, workspace_id=svc_workspace.id, preset_id=preset.id
            )
        )
        slugs[name] = preset.slug

    for name in ("alpha", "beta", "alpha"):
        await _run_and_call_the_model(svc_admin_role, slugs[name])

    assert [request.headers["authorization"] for request in isolate] == [
        "Bearer sk-synthetic-alpha",
        "Bearer sk-synthetic-beta",
        "Bearer sk-synthetic-alpha",
    ]


@pytest.mark.anyio
async def test_run_on_named_key_x_attributes_usage_and_enforces_credential_budget(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_admin_role: Role,
    isolate: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run on named key X attributes ledger/outbox/counters/reports to X and enforces X's cap."""
    del isolate, monkeypatch
    from decimal import Decimal

    import sqlalchemy as sa
    from litellm.proxy.proxy_server import ProxyException

    from tracecat.agent.usage.budget import BudgetedAgent
    from tracecat.agent.usage.budget_service import AgentBudgetService, load_run_budget
    from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
    from tracecat.agent.usage.reporting import AgentUsageReportingService
    from tracecat.agent.usage.rollup import rollup_usage_outbox_batch
    from tracecat.agent.usage.schemas import AgentBudgetUpsert
    from tracecat.agent.usage.types import BudgetScopes
    from tracecat.db.models import AgentUsageCounter, AgentUsageEvent
    from tracecat.exceptions import TracecatNotFoundError

    await gateway._credential_cache.clear()
    await gateway._org_has_budget_cache.clear()

    presets = AgentPresetService(session=session, role=svc_admin_role)
    keys = AgentProviderKeyService(session, role=svc_admin_role)

    preset_x = await presets.create_preset(
        AgentPresetCreate(
            name="Preset X",
            slug="preset-x",
            instructions="Answer briefly.",
            model_name="gpt-5",
            model_provider="openai",
        )
    )
    preset_y = await presets.create_preset(
        AgentPresetCreate(
            name="Preset Y",
            slug="preset-y",
            instructions="Answer briefly.",
            model_name="gpt-5",
            model_provider="openai",
        )
    )
    key_x = await keys.create_key(
        AgentProviderKeyCreate(
            provider="openai",
            name="key-x",
            credentials={"OPENAI_API_KEY": SecretStr("sk-synthetic-x")},
        )
    )
    key_y = await keys.create_key(
        AgentProviderKeyCreate(
            provider="openai",
            name="key-y",
            credentials={"OPENAI_API_KEY": SecretStr("sk-synthetic-y")},
        )
    )
    await keys.create_binding(
        AgentProviderKeyBindingCreate(
            key_id=key_x.id, workspace_id=svc_workspace.id, preset_id=preset_x.id
        )
    )
    await keys.create_binding(
        AgentProviderKeyBindingCreate(
            key_id=key_y.id, workspace_id=svc_workspace.id, preset_id=preset_y.id
        )
    )

    # Budget CRUD accepts a provisioned named provider key and rejects unknown UUIDs.
    budgets = AgentBudgetService(session=session, role=svc_admin_role)
    with pytest.raises(TracecatNotFoundError):
        await budgets.upsert_budget(
            AgentBudgetUpsert(
                scope_type=AgentBudgetScope.CREDENTIAL,
                scope_id=uuid.uuid4(),
                period=AgentBudgetPeriod.MONTHLY,
                cap_tokens=100,
            )
        )
    key_x_budget = await budgets.upsert_budget(
        AgentBudgetUpsert(
            scope_type=AgentBudgetScope.CREDENTIAL,
            scope_id=key_x.id,
            period=AgentBudgetPeriod.MONTHLY,
            cap_tokens=100,
        )
    )
    assert key_x_budget.budget.scope_id == key_x.id
    assert key_x_budget.budget.cap_tokens == 100

    # Managed routes leave credential budget enforcement to the gateway per call;
    # load_run_budget pins credential caps only for materialized direct routes.
    assert svc_admin_role.organization_id is not None
    run_scopes = BudgetScopes.resolve(
        organization_id=svc_admin_role.organization_id,
        workspace_id=svc_workspace.id,
        session_id=uuid.uuid4(),
        root_preset_id=preset_x.id,
    )
    managed_budget = await load_run_budget(
        role=svc_admin_role,
        scopes=run_scopes,
        root_model="gpt-5",
        agents={"gpt-5": BudgetedAgent(name="Preset X", catalog_id=None)},
    )
    assert managed_budget is None
    direct_budget = await load_run_budget(
        role=svc_admin_role,
        scopes=run_scopes,
        root_model="gpt-5",
        agents={"gpt-5": BudgetedAgent(name="Preset X", catalog_id=None)},
        materialized_credentials={"gpt-5": key_x.id},
    )
    assert direct_budget is not None
    assert direct_budget.has_caps

    # Prepare and execute one managed call on preset X (bound to key X).
    session_x_id = uuid.uuid4()
    args_x = AgentWorkflowArgs(
        role=svc_admin_role,
        agent_args=RunAgentArgs(
            session_id=session_x_id, user_prompt="hello", preset_slug=preset_x.slug
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    wf_x = DurableAgentWorkflow(args_x)
    wf_x.workspace_id = svc_workspace.id
    wf_x.organization_id = svc_admin_role.organization_id

    async def _run_activity(activity_fn, arg, **_kwargs):  # noqa: ANN001, ANN202
        return await activity_fn(arg)

    with patch.object(wf_x, "_execute_prep", AsyncMock(side_effect=_run_activity)):
        cfg_x, _ = await wf_x._prepare_agent_run(args_x)
    wf_x._llm_usage_claim = LLMUsageClaim(
        root_session_id=session_x_id,
        root_preset_id=preset_x.id,
        agent_preset_id=preset_x.id,
    )
    token_x = wf_x._mint_llm_gateway_token(cfg_x, routes={}, ttl_seconds=None)
    auth_x = await user_api_key_auth(request=_gateway_request(), api_key=token_x)

    handler = TracecatCallbackHandler()
    data_x = await handler.async_pre_call_hook(
        user_api_key_dict=auth_x,
        cache=cast(DualCache, object()),
        data={"model": cfg_x.model_name},
        call_type="completion",
    )
    assert isinstance(data_x, dict)
    usage_route = data_x["metadata"][gateway._USAGE_ROUTE_METADATA_KEY]
    assert usage_route["credential_id"] == str(key_x.id)

    # Record completion usage (120 tokens > 100 * 1.10 hard cap) and roll up outbox.
    await handler.async_log_success_event(
        kwargs={
            "litellm_params": {
                "metadata": {
                    "user_api_key_metadata": auth_x.metadata,
                    gateway._USAGE_ROUTE_METADATA_KEY: usage_route,
                }
            },
            "standard_logging_object": {
                "metadata": {
                    "usage_object": {
                        "prompt_tokens": 80,
                        "completion_tokens": 40,
                        "total_tokens": 120,
                    }
                }
            },
        },
        response_obj=None,
        start_time=None,
        end_time=None,
    )
    rolled = await rollup_usage_outbox_batch(session)
    assert rolled == 1

    # Ledger, counter, and both org + workspace usage reports attribute spend to key X.
    event = await session.scalar(
        sa.select(AgentUsageEvent).where(
            AgentUsageEvent.organization_id == svc_admin_role.organization_id,
            AgentUsageEvent.session_id == session_x_id,
        )
    )
    assert event is not None
    assert event.credential_id == key_x.id

    counter_x = await session.scalar(
        sa.select(AgentUsageCounter).where(
            AgentUsageCounter.organization_id == svc_admin_role.organization_id,
            AgentUsageCounter.scope_type == AgentBudgetScope.CREDENTIAL.value,
            AgentUsageCounter.scope_id == key_x.id,
        )
    )
    assert counter_x is not None
    assert counter_x.input_tokens == 80
    assert counter_x.output_tokens == 40
    assert counter_x.call_count == 1

    counter_y = await session.scalar(
        sa.select(AgentUsageCounter).where(
            AgentUsageCounter.organization_id == svc_admin_role.organization_id,
            AgentUsageCounter.scope_type == AgentBudgetScope.CREDENTIAL.value,
            AgentUsageCounter.scope_id == key_y.id,
        )
    )
    assert counter_y is None

    reporting = AgentUsageReportingService(session=session, role=svc_admin_role)
    org_report = await reporting.get_organization_usage()
    ws_report = await reporting.get_workspace_usage(svc_workspace.id)
    for report in (org_report, ws_report):
        by_cred = {row.scope_id: row for row in report.by_credential}
        assert key_x.id in by_cred
        assert key_y.id not in by_cred
        assert by_cred[key_x.id].name == "key-x"
        assert by_cred[key_x.id].totals.total_tokens == 120
        assert by_cred[key_x.id].totals.cost_usd == Decimal(0)

    # Next call on preset X (key X exhausted) is refused; preset Y (key Y) still passes.
    await gateway._org_has_budget_cache.clear()
    with pytest.raises(ProxyException) as exc_info:
        await handler.async_pre_call_hook(
            user_api_key_dict=auth_x,
            cache=cast(DualCache, object()),
            data={"model": cfg_x.model_name},
            call_type="completion",
        )
    assert str(exc_info.value.code) == "429"
    assert exc_info.value.type == "budget_exceeded"

    await _run_and_call_the_model(svc_admin_role, preset_y.slug)
