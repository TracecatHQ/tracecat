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
