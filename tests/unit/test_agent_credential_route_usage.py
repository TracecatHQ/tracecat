"""Direct-route usage is charged to the named provider key each route was resolved with."""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import orjson
import pytest
import sqlalchemy as sa

from tests.unit.agent_usage_fixtures import seed_usage_tenant
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.sandbox.llm_proxy import LLMRoute, LLMRoutingPlan, LLMSocketProxy
from tracecat.agent.sandbox.llm_usage_meter import LLMUsageRecorder
from tracecat.agent.usage.enums import AgentUsageScope
from tracecat.agent.usage.rollup import drain_usage_pending
from tracecat.agent.usage.types import LLMUsageAttribution
from tracecat.db.models import AgentUsageCounter, AgentUsageEvent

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
    usage_recorder: LLMUsageRecorder,
) -> AsyncIterator[httpx.AsyncClient]:
    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with tempfile.TemporaryDirectory(prefix="llm-cred-", dir="/tmp") as sock_dir:
        socket_path = Path(sock_dir) / "llm.sock"
        proxy = LLMSocketProxy(
            socket_path=socket_path,
            routing_plan=routing_plan,
            usage_recorder=usage_recorder,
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


async def test_root_and_passthrough_subagent_charge_their_own_keys(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Root on key A and a passthrough subagent on key B land on separate key counters."""
    del db
    async with seed_usage_tenant(monkeypatch, preset_on_root=True) as tenant:
        key_a_id = uuid.uuid4()
        key_b_id = uuid.uuid4()
        subagent_preset_id = uuid.uuid4()
        root_model = "ollama/root-model"
        sub_model = "subagent::sub-b::ollama/sub-model"

        def _handler(request: httpx.Request) -> httpx.Response:
            model = orjson.loads(request.content)["model"]
            usage = (
                {"input_tokens": 80, "output_tokens": 40}
                if model == "sub-model"
                else {"input_tokens": 50, "output_tokens": 50}
            )
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=orjson.dumps({"id": "msg", "type": "message", "usage": usage}),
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
                    preset_id=subagent_preset_id, preset_version_id=uuid.uuid4()
                )
            },
        )

        async with _running_proxy(
            handler=_handler, routing_plan=plan, usage_recorder=recorder
        ) as client:
            for model in (sub_model, root_model):
                response = await client.post(
                    "http://llm/v1/messages", json={"model": model, "messages": []}
                )
                assert response.status_code == 200
        await recorder.drain()
        await drain_usage_pending()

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
                            == AgentUsageScope.CREDENTIAL.value,
                        )
                    )
                ).all()
            }
            assert counters == {key_a_id: (50, 50, 1), key_b_id: (80, 40, 1)}
