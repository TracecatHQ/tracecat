"""Each LLM call lands in the usage ledger exactly once, from the gateway, the proxy or llm.py."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

import httpx
import orjson
import pytest
from litellm.caching.dual_cache import DualCache
from litellm.proxy._types import UserAPIKeyAuth
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tests.unit.test_agent_gateway import _make_request
from tests.unit.test_agent_llm_proxy import (
    _direct_plan,
    _forward,
    _request,
    _routing_plan,
)
from tracecat.agent import llm as llm_module
from tracecat.agent import metrics as agent_metrics
from tracecat.agent.gateway import TracecatCallbackHandler, user_api_key_auth
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.sandbox import llm_proxy
from tracecat.agent.sandbox.llm_proxy import LLMRoute, LLMSocketProxy
from tracecat.agent.sandbox.llm_usage_meter import (
    LLMUsageMeter,
    LLMUsageRecorder,
    prepare_metered_request,
)
from tracecat.agent.session.auto_title import AUTO_TITLE_SERVICE_ID
from tracecat.agent.tokens import LLMRouteClaim, mint_llm_token, verify_llm_token
from tracecat.agent.usage import service as usage_service
from tracecat.agent.usage.parsers import (
    usage_from_chat_completions,
    usage_from_messages,
)
from tracecat.agent.usage.service import cost_at_catalog_rates, record_llm_usage
from tracecat.agent.usage.types import (
    LLMCallTarget,
    LLMUsage,
    LLMUsageAttribution,
    LLMUsageClaim,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentCatalog,
    AgentSession,
    AgentSessionUsage,
    AgentUsageEvent,
    Organization,
    Workspace,
)

pytestmark = pytest.mark.usefixtures("db")

_LIST = {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}


@pytest.fixture
def recorder_uses_test_session(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def test_session() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        "tracecat.service.get_async_session_context_manager", test_session
    )


async def _catalog(
    session: AsyncSession,
    metadata: dict[str, Any],
    *,
    model_provider: str = "openai",
    organization_id: uuid.UUID | None = None,
) -> AgentCatalog:
    row = AgentCatalog(
        organization_id=organization_id,
        model_provider=model_provider,
        model_name=f"model-{uuid.uuid4()}",
        model_metadata=metadata,
    )
    session.add(row)
    await session.commit()
    return row


async def _ledger(
    session: AsyncSession, session_id: uuid.UUID
) -> list[AgentUsageEvent]:
    rows = await session.scalars(
        select(AgentUsageEvent)
        .where(AgentUsageEvent.session_id == session_id)
        .order_by(AgentUsageEvent.created_at)
    )
    return list(rows.all())


async def _totals(session: AsyncSession, session_id: uuid.UUID) -> tuple[Any, ...]:
    """Sum a session's ledger rows; cost sums priced rows and is None without any."""
    rows = await _ledger(session, session_id)
    costs = [row.cost_usd for row in rows if row.cost_usd is not None]
    return (
        sum(row.input_tokens for row in rows),
        sum(row.output_tokens for row in rows),
        sum(row.cache_read_tokens for row in rows),
        sum(row.cache_write_tokens for row in rows),
        sum(costs, Decimal(0)) if costs else None,
    )


async def _gateway_call(
    monkeypatch: pytest.MonkeyPatch,
    *,
    workspace: Workspace,
    session_id: uuid.UUID,
    provider: str,
    catalog_id: uuid.UUID,
    usage_object: dict[str, Any],
    token_metadata: dict[str, Any] | None = None,
    request_model: str = "route-model",
) -> None:
    """Run a managed call through the pre-call and success hooks."""

    async def credentials(**_: object) -> dict[str, str]:
        return {"API_KEY": "synthetic-key"}

    monkeypatch.setattr("tracecat.agent.gateway.get_provider_credentials", credentials)
    monkeypatch.setattr(
        "tracecat.agent.gateway._inject_provider_credentials", lambda *_: None
    )
    token_metadata = {
        "workspace_id": str(workspace.id),
        "organization_id": str(workspace.organization_id),
        "session_id": str(session_id),
        "model": "upstream-model",
        "provider": provider,
        "catalog_id": str(catalog_id),
        "usage": LLMUsageClaim().model_dump(mode="json"),
        **(token_metadata or {}),
    }
    handler = TracecatCallbackHandler()
    # LiteLLM copies the verified key's metadata into the request metadata.
    data = await handler.async_pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(api_key="llm-token", metadata=token_metadata),
        cache=cast(DualCache, object()),
        data={
            "model": request_model,
            "metadata": {"user_api_key_metadata": token_metadata},
        },
        call_type="completion",
    )
    await handler.async_log_success_event(
        kwargs={
            "litellm_params": {"metadata": data["metadata"]},
            "standard_logging_object": {"metadata": {"usage_object": usage_object}},
        },
        response_obj=None,
        start_time=None,
        end_time=None,
    )


# Chat-shaped usage as LiteLLM logs it: prompt_tokens includes cache reads.
_CHAT_USAGE_OBJECT = {
    "prompt_tokens": 70,
    "completion_tokens": 30,
    "prompt_tokens_details": {"cached_tokens": 20},
}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "metadata", "usage_cost", "expected_cost"),
    [
        pytest.param("openai", _LIST, {}, "0.00013", id="list"),
        pytest.param(
            "openai",
            {**_LIST, "cache_read_input_token_cost": 1e-7},
            {},
            "0.000112",
            id="cache-read-rate",
        ),
        pytest.param(
            "openrouter",
            _LIST,
            {"cost": 0.5},
            "0.00013",
            id="reported-cost-ignored",
        ),
        pytest.param("anthropic", {}, {}, None, id="unpriced"),
    ],
)
async def test_gateway_success_hook_records_managed_call_once(
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    metadata: dict[str, Any],
    usage_cost: dict[str, Any],
    expected_cost: str | None,
) -> None:
    catalog = await _catalog(session, metadata)

    await _gateway_call(
        monkeypatch,
        workspace=svc_workspace,
        session_id=mock_agent_session.id,
        provider=provider,
        catalog_id=catalog.id,
        usage_object={**_CHAT_USAGE_OBJECT, **usage_cost},
    )

    assert await _totals(session, mock_agent_session.id) == (
        50,
        30,
        20,
        0,
        None if expected_cost is None else Decimal(expected_cost),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model_provider", "metadata", "org_owned", "expected_cost"),
    [
        pytest.param("openai", _LIST, False, Decimal("0.001"), id="platform-row"),
        pytest.param("bedrock", _LIST, True, Decimal("0.001"), id="org-row-with-rates"),
        pytest.param(
            "bedrock",
            {"model_id": "anthropic.claude-sonnet-4-5-20250929-v1:0"},
            True,
            None,
            id="cloud-row-without-rates",
        ),
    ],
)
async def test_call_is_priced_at_its_catalog_rows_list_rates(
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    model_provider: str,
    metadata: dict[str, Any],
    org_owned: bool,
    expected_cost: Decimal | None,
) -> None:
    catalog = await _catalog(
        session,
        metadata,
        model_provider=model_provider,
        organization_id=svc_workspace.organization_id if org_owned else None,
    )

    await record_llm_usage(
        _attribution(svc_workspace, mock_agent_session.id),
        service_id="tracecat-agent-executor",
        target=LLMCallTarget(
            model_provider=model_provider,
            model_name=catalog.model_name,
            catalog_id=catalog.id,
        ),
        usage=LLMUsage(input_tokens=1000),
    )

    [row] = await _ledger(session, mock_agent_session.id)
    assert row.cost_usd == expected_cost


@pytest.mark.anyio
@pytest.mark.parametrize(
    "another_orgs_row", [False, True], ids=["missing", "other-org"]
)
async def test_call_without_a_visible_catalog_row_is_unpriced(
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    another_orgs_row: bool,
) -> None:
    catalog_id = uuid.uuid4()
    if another_orgs_row:
        other_org = Organization(
            name="Other organization", slug=f"other-{uuid.uuid4().hex[:8]}"
        )
        session.add(other_org)
        await session.flush()
        catalog_id = (await _catalog(session, _LIST, organization_id=other_org.id)).id

    await record_llm_usage(
        _attribution(svc_workspace, mock_agent_session.id),
        service_id="tracecat-agent-executor",
        target=LLMCallTarget(
            model_provider="openai", model_name="gone", catalog_id=catalog_id
        ),
        usage=LLMUsage(input_tokens=1000),
    )

    [row] = await _ledger(session, mock_agent_session.id)
    assert row.cost_usd is None
    assert (await _totals(session, mock_agent_session.id))[4] is None


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        pytest.param(
            {
                **_LIST,
                "cache_read_input_token_cost": 1e-7,
                "cache_creation_input_token_cost": 3e-6,
            },
            Decimal("0.0000031"),
            id="cache-rates",
        ),
        pytest.param(_LIST, Decimal("0.000002"), id="cache-falls-back-to-input"),
        pytest.param({"input_cost_per_token": 1e-6}, None, id="no-output-rate"),
        pytest.param({**_LIST, "input_cost_per_token": -1e-6}, None, id="negative"),
        pytest.param({**_LIST, "input_cost_per_token": True}, None, id="bool"),
        pytest.param({**_LIST, "output_cost_per_token": float("nan")}, None, id="nan"),
        pytest.param({**_LIST, "input_cost_per_token": "1e-6"}, None, id="string"),
    ],
)
def test_cost_at_catalog_rates(
    metadata: dict[str, Any], expected: Decimal | None
) -> None:
    usage = LLMUsage(cache_read_tokens=1, cache_write_tokens=1)
    assert cost_at_catalog_rates(usage, metadata) == expected


def _sse(*events: dict[str, Any]) -> bytes:
    return b"".join(b"data: " + orjson.dumps(event) + b"\n\n" for event in events)


_MESSAGES_STREAM = _sse(
    {
        "type": "message_start",
        "message": {
            "usage": {
                "input_tokens": 50,
                "cache_read_input_tokens": 20,
                "cache_creation_input_tokens": 10,
                "output_tokens": 1,
            }
        },
    },
    {"type": "message_delta", "usage": {"output_tokens": 30}},
    {"type": "message_stop"},
)
_RESPONSES_USAGE = {
    "input_tokens": 70,
    "input_tokens_details": {"cached_tokens": 20},
    "output_tokens": 30,
}
_CHAT_USAGE = {
    "prompt_tokens": 80,
    "completion_tokens": 30,
    "prompt_tokens_details": {"cached_tokens": 20},
    "cache_creation_input_tokens": 10,
}
_CHAT_STREAM = (
    _sse(
        {"choices": [{"delta": {"content": "hi"}}]},
        {"choices": [], "usage": _CHAT_USAGE},
    )
    + b"data: [DONE]\n\n"
)
_DIRECT_CASES = [
    # (path, request stream flag, response content type, body, expected cache writes)
    pytest.param(
        "/v1/messages",
        True,
        "text/event-stream",
        _MESSAGES_STREAM,
        10,
        id="messages-stream",
    ),
    pytest.param(
        "/v1/responses",
        True,
        "text/event-stream",
        _sse(
            {"type": "response.created", "response": {"usage": None}},
            {"type": "response.completed", "response": {"usage": _RESPONSES_USAGE}},
        ),
        0,
        id="responses-stream",
    ),
    pytest.param(
        "/v1/responses",
        True,
        "text/event-stream",
        _sse(
            {"type": "response.created", "response": {"usage": None}},
            {"type": "response.incomplete", "response": {"usage": _RESPONSES_USAGE}},
        ),
        0,
        id="responses-incomplete-stream",
    ),
    pytest.param(
        "/v1/chat/completions",
        True,
        "text/event-stream",
        _CHAT_STREAM,
        10,
        id="chat-stream",
    ),
    pytest.param(
        "/v1/chat/completions",
        True,
        "text/event-stream",
        _CHAT_STREAM.replace(b"\n\n", b"\r\n\r\n"),
        10,
        id="chat-stream-crlf",
    ),
    pytest.param(
        "/v1/chat/completions",
        False,
        "application/json",
        orjson.dumps({"choices": [], "usage": _CHAT_USAGE}),
        10,
        id="chat-json",
    ),
]


def _metered_plan(catalog_id: uuid.UUID):
    return _direct_plan(
        "https://provider.example", alias="direct-model", catalog_id=catalog_id
    )


def _attribution(workspace: Workspace, session_id: uuid.UUID) -> LLMUsageAttribution:
    return LLMUsageAttribution(
        session_id=session_id,
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "streaming", "content_type", "body", "cache_writes"), _DIRECT_CASES
)
async def test_proxy_records_direct_call_once(
    tmp_path: Path,
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    path: str,
    streaming: bool,
    content_type: str,
    body: bytes,
    cache_writes: int,
) -> None:
    catalog = await _catalog(session, _LIST)

    await _forward(
        tmp_path,
        lambda _: httpx.Response(
            200, headers={"Content-Type": content_type}, content=body
        ),
        _request({"model": "direct-model", "stream": streaming}, path=path),
        routing_plan=_metered_plan(catalog.id),
        usage_attribution=_attribution(svc_workspace, mock_agent_session.id),
    )

    assert await _totals(session, mock_agent_session.id) == (
        50,
        30,
        20,
        cache_writes,
        Decimal("0.00011") + Decimal("0.000001") * (20 + cache_writes),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model", "path", "body", "attributed"),
    [
        pytest.param(
            "managed-model", "/v1/messages", _MESSAGES_STREAM, True, id="managed"
        ),
        pytest.param(
            "direct-model",
            "/v1/messages/count_tokens",
            orjson.dumps({"input_tokens": 50}),
            True,
            id="count-tokens",
        ),
        pytest.param(
            "direct-model",
            "/v1/messages",
            _MESSAGES_STREAM.rsplit(b"data: ", 1)[0],
            True,
            id="dropped-stream",
        ),
        pytest.param(
            "direct-model",
            "/v1/messages",
            _MESSAGES_STREAM,
            False,
            id="no-attribution",
        ),
    ],
)
async def test_proxy_skips_calls_it_must_not_record(
    tmp_path: Path,
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    model: str,
    path: str,
    body: bytes,
    attributed: bool,
) -> None:
    catalog = await _catalog(session, _LIST)
    content_type = (
        "text/event-stream" if b"message_start" in body else "application/json"
    )

    await _forward(
        tmp_path,
        lambda _: httpx.Response(
            200, headers={"Content-Type": content_type}, content=body
        ),
        _request({"model": model}, path=path),
        routing_plan=_metered_plan(catalog.id),
        usage_attribution=_attribution(svc_workspace, mock_agent_session.id)
        if attributed
        else None,
    )

    assert await _totals(session, mock_agent_session.id) == (0, 0, 0, 0, None)


_CHAT = "/v1/chat/completions?beta=true"


@pytest.mark.parametrize(
    ("route_path", "body", "expected"),
    [
        pytest.param(
            "/v1/chat/completions",
            {"stream": True, "stream_options": {"x": 1}},
            {"x": 1, "include_usage": True},
            id="stream-without-flag",
        ),
        pytest.param(
            "/v1/chat/completions",
            {"stream": True, "stream_options": {"include_usage": False}},
            {"include_usage": False},
            id="caller-choice-kept",
        ),
        pytest.param("/v1/chat/completions", {"stream": False}, None, id="no-stream"),
        pytest.param(
            "/v1/completions",
            {"stream": True},
            {"include_usage": True},
            id="legacy-completions",
        ),
        pytest.param("/v1/responses", {"stream": True}, None, id="other-route"),
    ],
)
def test_prepare_metered_request_asks_only_chat_streams_for_usage(
    route_path: str,
    body: dict[str, Any],
    expected: dict[str, Any] | None,
) -> None:
    original = orjson.loads(orjson.dumps(body))

    prepared = prepare_metered_request(route_path, body)

    assert prepared.get("stream_options") == expected
    assert body == original


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model", "path", "attributed", "expected"),
    [
        pytest.param(
            "direct-model", _CHAT, True, {"include_usage": True}, id="metered"
        ),
        pytest.param("direct-model", "/v1/responses", True, None, id="other-route"),
        pytest.param("managed-model", _CHAT, True, None, id="managed"),
        pytest.param("direct-model", _CHAT, False, None, id="no-recorder"),
    ],
)
async def test_proxy_requests_usage_only_for_metered_chat_completions(
    tmp_path: Path,
    model: str,
    path: str,
    attributed: bool,
    expected: dict[str, Any] | None,
) -> None:
    upstream_bodies: list[dict[str, Any]] = []

    def capture(request: httpx.Request) -> httpx.Response:
        upstream_bodies.append(orjson.loads(request.content))
        return httpx.Response(
            200, headers={"Content-Type": "application/json"}, json={"choices": []}
        )

    attribution = LLMUsageAttribution(
        session_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )
    await _forward(
        tmp_path,
        capture,
        _request({"model": model, "stream": True}, path=path),
        routing_plan=_metered_plan(uuid.uuid4()),
        usage_attribution=attribution if attributed else None,
    )

    [upstream_body] = upstream_bodies
    assert upstream_body.get("stream_options") == expected


def _raise_on_add(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: object, **__: object) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(usage_service.AgentUsageService, "add_llm_call", fail)


def _stall_on_add(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stall(*_: object, **__: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(usage_service.AgentUsageService, "add_llm_call", stall)


def _stall_on_session_open(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def stalled_session(**_: object) -> AsyncIterator[object]:
        await asyncio.Event().wait()
        yield object()

    monkeypatch.setattr(
        usage_service.AgentUsageService, "with_session", stalled_session
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "inject_failure",
    [
        pytest.param(_raise_on_add, id="raises"),
        pytest.param(_stall_on_add, id="stalled-statement"),
        pytest.param(_stall_on_session_open, id="stalled-session-open"),
    ],
)
async def test_record_llm_usage_swallows_failures(
    monkeypatch: pytest.MonkeyPatch,
    inject_failure: Callable[[pytest.MonkeyPatch], None],
) -> None:
    reader = InMemoryMetricReader()
    monkeypatch.setattr(
        agent_metrics,
        "_instruments",
        agent_metrics._Instruments.create(
            MeterProvider(metric_readers=[reader]).get_meter("tracecat.agent")
        ),
    )
    monkeypatch.setattr(usage_service, "_RECORD_TIMEOUT_SECONDS", 0.05)
    inject_failure(monkeypatch)
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        service_id="tracecat-agent-executor",
        target=LLMCallTarget(model_provider="openai", model_name="gpt-test"),
        usage=LLMUsage(input_tokens=1),
    )

    metrics_data = reader.get_metrics_data()
    assert metrics_data is not None
    [point] = [
        point
        for resource in metrics_data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "agent.usage.record_failures"
        for point in metric.data.data_points
    ]
    assert isinstance(point, NumberDataPoint) and point.value == 1
    assert dict(point.attributes or {}) == {"service_id": "tracecat-agent-executor"}


def test_chat_completions_parser_reads_openrouter_cache_writes() -> None:
    usage = usage_from_chat_completions(
        {
            "prompt_tokens": 194,
            "completion_tokens": 2,
            "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 100},
        }
    )
    assert (usage.input_tokens, usage.cache_write_tokens) == (94, 100)


def test_parsers_ignore_non_finite_values() -> None:
    usage = usage_from_messages({"input_tokens": float("nan"), "output_tokens": 5})
    assert (usage.input_tokens, usage.output_tokens) == (0, 5)


def test_messages_stream_without_usage_is_not_counted() -> None:
    meter = LLMUsageMeter.for_response(
        method="POST",
        route_path="/v1/messages",
        status_code=200,
        content_type="text/event-stream",
    )
    assert meter is not None
    meter.observe(b'event: message_stop\ndata: {"type": "message_stop"}\n\n')
    usage = meter.finish()
    assert usage is not None and usage.is_empty


@pytest.mark.parametrize(
    ("route_path", "events"),
    [
        pytest.param(
            "/v1/messages",
            b'data: {"type": "message_start", "message": {"usage": {"input_tokens": 7}}}\n\n'
            b'data: {"type": "message_stop"}',
            id="messages",
        ),
        pytest.param(
            "/v1/chat/completions",
            b'data: {"choices": [], "usage": {"prompt_tokens": 7}}',
            id="chat-completions",
        ),
    ],
)
def test_stream_ending_without_a_blank_line_is_counted(
    route_path: str, events: bytes
) -> None:
    meter = LLMUsageMeter.for_response(
        method="POST",
        route_path=route_path,
        status_code=200,
        content_type="text/event-stream",
    )
    assert meter is not None
    meter.observe(events)
    usage = meter.finish()
    assert usage is not None and usage.input_tokens == 7


@pytest.mark.anyio
async def test_record_llm_usage_skips_calls_without_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[object] = []
    monkeypatch.setattr(
        usage_service.AgentUsageService,
        "with_session",
        lambda **kwargs: opened.append(kwargs),
    )
    await record_llm_usage(
        LLMUsageAttribution(
            session_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        service_id="tracecat-llm-gateway",
        target=LLMCallTarget(model_provider="openai", model_name="gpt-test"),
        usage=LLMUsage(),
    )
    assert opened == []


def _identifiers(row: AgentUsageEvent) -> dict[str, Any]:
    return {
        "organization_id": row.organization_id,
        "workspace_id": row.workspace_id,
        "run_id": row.run_id,
        "user_id": row.user_id,
        "agent_preset_id": row.agent_preset_id,
        "agent_preset_version_id": row.agent_preset_version_id,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "model_provider": row.model_provider,
        "model_name": row.model_name,
        "catalog_id": row.catalog_id,
        "service_id": row.service_id,
    }


_CLAIM = LLMUsageClaim(
    run_id=uuid.uuid4(),
    user_id=uuid.uuid4(),
    agent_preset_id=uuid.uuid4(),
    agent_preset_version_id=uuid.uuid4(),
    entity_type="case",
    entity_id=uuid.uuid4(),
)
_SUBAGENT_PRESET = AgentPresetVersionRef(
    preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
)
_CLAIM_IDENTIFIERS = {
    "run_id": _CLAIM.run_id,
    "user_id": _CLAIM.user_id,
    "agent_preset_id": _CLAIM.agent_preset_id,
    "agent_preset_version_id": _CLAIM.agent_preset_version_id,
    "entity_type": "case",
    "entity_id": _CLAIM.entity_id,
}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("usage", "routes", "request_model", "expected"),
    [
        pytest.param(
            _CLAIM,
            None,
            "route-model",
            {**_CLAIM_IDENTIFIERS, "model_name": "upstream-model"},
            id="root",
        ),
        pytest.param(
            _CLAIM,
            {
                "subagent-route": LLMRouteClaim(
                    model="subagent-model",
                    provider="openai",
                    agent_preset=_SUBAGENT_PRESET,
                )
            },
            "subagent-route",
            {
                **_CLAIM_IDENTIFIERS,
                "agent_preset_id": _SUBAGENT_PRESET.preset_id,
                "agent_preset_version_id": _SUBAGENT_PRESET.preset_version_id,
                "model_name": "subagent-model",
            },
            id="subagent",
        ),
        pytest.param(
            None,
            None,
            "route-model",
            {
                "run_id": None,
                "user_id": None,
                "agent_preset_id": None,
                "agent_preset_version_id": None,
                "entity_type": None,
                "entity_id": None,
                "model_name": "upstream-model",
            },
            id="legacy",
        ),
    ],
)
async def test_gateway_ledger_row_carries_token_attribution(
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    monkeypatch: pytest.MonkeyPatch,
    usage: LLMUsageClaim | None,
    routes: dict[str, LLMRouteClaim] | None,
    request_model: str,
    expected: dict[str, Any],
) -> None:
    catalog = await _catalog(session, _LIST)
    token_metadata: dict[str, Any] = {}
    if usage is not None:
        token_metadata["usage"] = usage.model_dump(mode="json")
    if routes is not None:
        token_metadata["routes"] = {
            key: route.model_copy(update={"catalog_id": catalog.id}).model_dump(
                mode="json"
            )
            for key, route in routes.items()
        }

    await _gateway_call(
        monkeypatch,
        workspace=svc_workspace,
        session_id=mock_agent_session.id,
        provider="openai",
        catalog_id=catalog.id,
        usage_object=_CHAT_USAGE_OBJECT,
        token_metadata=token_metadata,
        request_model=request_model,
    )

    [row] = await _ledger(session, mock_agent_session.id)
    assert _identifiers(row) == {
        "organization_id": svc_workspace.organization_id,
        "workspace_id": svc_workspace.id,
        "model_provider": "openai",
        "catalog_id": catalog.id,
        "service_id": "tracecat-llm-gateway",
        **expected,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("subagent", [False, True], ids=["root", "subagent"])
async def test_proxy_ledger_row_carries_attribution_and_subagent_preset(
    tmp_path: Path,
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    subagent: bool,
) -> None:
    catalog = await _catalog(session, _LIST)
    subagent_preset = AgentPresetVersionRef(
        preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
    )
    attribution = LLMUsageAttribution(
        session_id=mock_agent_session.id,
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        run_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        agent_preset_id=uuid.uuid4(),
        agent_preset_version_id=uuid.uuid4(),
        entity_type="workflow",
        entity_id=uuid.uuid4(),
    )
    plan = _routing_plan(
        direct_routes={
            "direct-model": LLMRoute(
                base_url="https://provider.example",
                model_provider="openai",
                catalog_id=catalog.id,
                upstream_model_name="subagent-model" if subagent else None,
            )
        }
    )

    await _forward(
        tmp_path,
        lambda _: httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=_MESSAGES_STREAM
        ),
        _request({"model": "direct-model", "stream": True}),
        routing_plan=plan,
        usage_attribution=attribution,
        subagent_presets={"direct-model": subagent_preset} if subagent else {},
    )

    [row] = await _ledger(session, mock_agent_session.id)
    assert _identifiers(row) == {
        "organization_id": svc_workspace.organization_id,
        "workspace_id": svc_workspace.id,
        "run_id": attribution.run_id,
        "user_id": attribution.user_id,
        "agent_preset_id": subagent_preset.preset_id
        if subagent
        else attribution.agent_preset_id,
        "agent_preset_version_id": subagent_preset.preset_version_id
        if subagent
        else attribution.agent_preset_version_id,
        "entity_type": "workflow",
        "entity_id": attribution.entity_id,
        "model_provider": "openai",
        "model_name": "subagent-model" if subagent else "direct-model",
        "catalog_id": catalog.id,
        "service_id": "tracecat-agent-executor",
    }


def _auto_title_role(workspace: Workspace, user_id: uuid.UUID) -> Role:
    return Role(
        type="service",
        user_id=user_id,
        service_id=AUTO_TITLE_SERVICE_ID,
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        scopes=SERVICE_PRINCIPAL_SCOPES[AUTO_TITLE_SERVICE_ID],
    )


@pytest.mark.anyio
async def test_direct_completion_ledger_row_carries_role_user(
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = await _catalog(session, _LIST)
    user_id = uuid.uuid4()

    async def passthrough(**_: object) -> tuple[str, LLMUsage]:
        return "title", LLMUsage(input_tokens=5, output_tokens=2)

    monkeypatch.setattr(llm_module, "_call_passthrough", passthrough)
    await llm_module.complete_with_target(
        target=llm_module.ResolvedCompletionTarget(
            model_name="direct-model",
            model_provider="openai",
            catalog_id=catalog.id,
            passthrough=True,
            base_url="https://provider.example/v1",
        ),
        prompt="hi",
        system_prompt="title it",
        role=_auto_title_role(svc_workspace, user_id),
        agent_session_id=mock_agent_session.id,
    )

    [row] = await _ledger(session, mock_agent_session.id)
    assert _identifiers(row) == {
        "organization_id": svc_workspace.organization_id,
        "workspace_id": svc_workspace.id,
        "run_id": None,
        "user_id": user_id,
        "agent_preset_id": None,
        "agent_preset_version_id": None,
        "entity_type": None,
        "entity_id": None,
        "model_provider": "openai",
        "model_name": "direct-model",
        "catalog_id": catalog.id,
        "service_id": AUTO_TITLE_SERVICE_ID,
    }


async def _managed_completion(
    workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_id: uuid.UUID,
    agent_session_id: uuid.UUID,
) -> tuple[str, str]:
    """Run an auto-title completion on a managed model; return its body model and token."""
    calls: list[tuple[str, str]] = []

    async def call_litellm(*, model: str, token: str, **_: object) -> str:
        calls.append((model, token))
        return "title"

    monkeypatch.setattr(llm_module, "_call_litellm", call_litellm)
    await llm_module.complete_with_target(
        target=llm_module.ResolvedCompletionTarget(
            model_name="claude-test",
            model_provider="anthropic",
            catalog_id=None,
            passthrough=False,
        ),
        prompt="hi",
        system_prompt="title it",
        role=_auto_title_role(workspace, user_id),
        agent_session_id=agent_session_id,
    )
    [call] = calls
    return call


@pytest.mark.anyio
async def test_managed_completion_token_names_role_user_and_catalog_model(
    svc_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id = uuid.uuid4()

    request_model, token = await _managed_completion(
        svc_workspace, monkeypatch, user_id=user_id, agent_session_id=uuid.uuid4()
    )

    claims = verify_llm_token(token)
    # As in durable runs: the body names LiteLLM's route, the token the catalog model.
    assert request_model == "anthropic/claude-test"
    assert claims.model == "claude-test"
    assert claims.usage == LLMUsageClaim(user_id=user_id)


@pytest.mark.anyio
async def test_gateway_routes_managed_completion_and_records_catalog_model(
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid.uuid4()
    request_model, token = await _managed_completion(
        svc_workspace,
        monkeypatch,
        user_id=user_id,
        agent_session_id=mock_agent_session.id,
    )

    async def credentials(**_: object) -> dict[str, str]:
        return {"ANTHROPIC_API_KEY": "synthetic-key"}

    monkeypatch.setattr("tracecat.agent.gateway.get_provider_credentials", credentials)
    body = {"model": request_model, "messages": []}
    auth = await user_api_key_auth(
        _make_request("/chat/completions", json_body=body), api_key=token
    )
    handler = TracecatCallbackHandler()
    data = await handler.async_pre_call_hook(
        user_api_key_dict=auth,
        cache=cast(DualCache, object()),
        data={**body, "metadata": {"user_api_key_metadata": auth.metadata}},
        call_type="completion",
    )
    await handler.async_log_success_event(
        kwargs={
            "litellm_params": {"metadata": data["metadata"]},
            "standard_logging_object": {
                "metadata": {"usage_object": _CHAT_USAGE_OBJECT}
            },
        },
        response_obj=None,
        start_time=None,
        end_time=None,
    )

    # LiteLLM routes on the hook's model: the anthropic/* deployment.
    assert data["model"] == "anthropic/claude-test"
    [row] = await _ledger(session, mock_agent_session.id)
    assert (row.model_name, row.user_id) == ("claude-test", user_id)


@pytest.mark.anyio
async def test_proxy_direct_child_token_writes_child_ledger_and_session_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent root and child calls on one direct route write separate ledger rows and totals."""
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        "tracecat.service.get_async_session_context_manager", lambda: sessions()
    )
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_BASE_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_MAX_DELAY_SECONDS", 0.0)
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    root_preset = AgentPresetVersionRef(
        preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
    )
    child_preset = AgentPresetVersionRef(
        preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
    )
    fallback_subagent_preset = AgentPresetVersionRef(
        preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
    )
    root_run_id = uuid.uuid4()
    child_run_id = uuid.uuid4()
    plain_child_run_id = uuid.uuid4()
    user_id = uuid.uuid4()
    entity_id = uuid.uuid4()

    try:
        async with sessions() as db_session:
            db_session.add(
                Organization(
                    id=organization_id,
                    name="Direct child usage test org",
                    slug=f"direct-child-{organization_id.hex[:8]}",
                )
            )
            await db_session.flush()
            db_session.add(
                Workspace(
                    id=workspace_id,
                    name="direct-child-usage",
                    organization_id=organization_id,
                )
            )
            await db_session.flush()
            catalog = AgentCatalog(
                organization_id=organization_id,
                model_provider="openai",
                model_name=f"shared-direct-{uuid.uuid4().hex[:8]}",
                model_metadata=_LIST,
            )
            db_session.add(catalog)
            root_session = AgentSession(
                title="Root direct session",
                workspace_id=workspace_id,
                entity_type="workflow",
                entity_id=entity_id,
            )
            db_session.add(root_session)
            await db_session.flush()
            child_session = AgentSession(
                title="Preset child direct session",
                workspace_id=workspace_id,
                entity_type="workflow",
                entity_id=entity_id,
                spawned_by_session_id=root_session.id,
            )
            plain_child_session = AgentSession(
                title="Preset-less child direct session",
                workspace_id=workspace_id,
                entity_type="workflow",
                entity_id=entity_id,
                spawned_by_session_id=root_session.id,
            )
            db_session.add_all([child_session, plain_child_session])
            await db_session.commit()

        root_attribution = LLMUsageAttribution(
            session_id=root_session.id,
            workspace_id=workspace_id,
            organization_id=organization_id,
            run_id=root_run_id,
            user_id=user_id,
            agent_preset_id=root_preset.preset_id,
            agent_preset_version_id=root_preset.preset_version_id,
            entity_type="workflow",
            entity_id=entity_id,
        )

        def token_for(
            session_id: uuid.UUID,
            *,
            run_id: uuid.UUID,
            preset: AgentPresetVersionRef | None,
        ) -> str:
            return mint_llm_token(
                workspace_id=workspace_id,
                organization_id=organization_id,
                session_id=session_id,
                model="direct-model",
                provider="openai",
                usage=LLMUsageClaim(
                    run_id=run_id,
                    user_id=user_id,
                    agent_preset_id=preset.preset_id if preset else None,
                    agent_preset_version_id=(
                        preset.preset_version_id if preset else None
                    ),
                    entity_type="workflow",
                    entity_id=entity_id,
                ),
            )

        root_token = token_for(root_session.id, run_id=root_run_id, preset=root_preset)
        child_token = token_for(
            child_session.id, run_id=child_run_id, preset=child_preset
        )
        plain_child_token = token_for(
            plain_child_session.id, run_id=plain_child_run_id, preset=None
        )

        plan = _routing_plan(
            direct_routes={
                "direct-model": LLMRoute(
                    base_url="https://provider.example",
                    model_provider="openai",
                    catalog_id=catalog.id,
                ),
                "subagent-fallback-model": LLMRoute(
                    base_url="https://provider.example",
                    model_provider="openai",
                    catalog_id=catalog.id,
                ),
            },
            direct_authorizations={
                "direct-model": "Bearer byo-direct-key",
                "subagent-fallback-model": "Bearer byo-direct-key",
            },
        )

        class _MidStreamDrop(httpx.AsyncByteStream):
            def __init__(self, request: httpx.Request) -> None:
                self._request = request

            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield _sse(
                    {
                        "type": "message_start",
                        "message": {
                            "usage": {"input_tokens": 999, "output_tokens": 99}
                        },
                    }
                )
                raise httpx.ReadError("provider disconnected", request=self._request)

        overlap_gate = asyncio.Barrier(3)
        child_retry_attempts = 0
        upstream_auths: list[str] = []

        async def handle_upstream(request: httpx.Request) -> httpx.Response:
            nonlocal child_retry_attempts
            upstream_auths.append(request.headers.get("authorization", ""))
            payload = orjson.loads(request.content)
            caller = payload["messages"][0]["content"]
            if caller in {"root-stream", "plain-child-stream"} or (
                caller == "child-stream" and child_retry_attempts == 0
            ):
                await overlap_gate.wait()
            if caller == "child-stream":
                child_retry_attempts += 1
                if child_retry_attempts == 1:
                    return httpx.Response(429, headers={"Retry-After": "0"}, json={})
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=_sse(
                        {
                            "type": "message_start",
                            "message": {
                                "usage": {"input_tokens": 100, "output_tokens": 1}
                            },
                        },
                        {"type": "message_delta", "usage": {"output_tokens": 40}},
                        {"type": "message_stop"},
                    ),
                )
            if caller == "child-dropped":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    stream=_MidStreamDrop(request),
                )
            if caller == "root-stream":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=_sse(
                        {
                            "type": "message_start",
                            "message": {
                                "usage": {"input_tokens": 20, "output_tokens": 1}
                            },
                        },
                        {"type": "message_delta", "usage": {"output_tokens": 10}},
                        {"type": "message_stop"},
                    ),
                )
            if caller == "plain-child-stream":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=_sse(
                        {
                            "type": "message_start",
                            "message": {
                                "usage": {"input_tokens": 15, "output_tokens": 1}
                            },
                        },
                        {"type": "message_delta", "usage": {"output_tokens": 5}},
                        {"type": "message_stop"},
                    ),
                )
            if caller == "root-json":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    content=orjson.dumps(
                        {
                            "choices": [],
                            "usage": {"prompt_tokens": 30, "completion_tokens": 15},
                        }
                    ),
                )
            if caller == "child-json":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    content=orjson.dumps(
                        {
                            "choices": [],
                            "usage": {"prompt_tokens": 60, "completion_tokens": 25},
                        }
                    ),
                )
            raise AssertionError(f"Unexpected caller: {caller}")

        # pytest's per-test directory can exceed macOS's Unix socket path limit.
        with TemporaryDirectory() as socket_dir:
            socket_path = Path(socket_dir) / "llm.sock"
            proxy = LLMSocketProxy(
                socket_path=socket_path,
                routing_plan=plan,
                usage_recorder=LLMUsageRecorder(
                    root_attribution,
                    subagent_presets={
                        "subagent-fallback-model": fallback_subagent_preset
                    },
                ),
            )
            await proxy.start()
            try:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handle_upstream)
                ) as upstream_client:
                    proxy._client = upstream_client
                    proxy._direct_client = upstream_client
                    async with httpx.AsyncClient(
                        transport=httpx.AsyncHTTPTransport(uds=str(socket_path))
                    ) as runtime_client:

                        async def call(
                            path: str,
                            token: str,
                            caller: str,
                            *,
                            stream: bool,
                            model: str = "direct-model",
                        ) -> httpx.Response:
                            return await runtime_client.post(
                                f"http://localhost{path}",
                                headers={"Authorization": f"Bearer {token}"},
                                json={
                                    "model": model,
                                    "stream": stream,
                                    "messages": [{"role": "user", "content": caller}],
                                },
                            )

                        async def call_dropped() -> bool:
                            try:
                                resp = await call(
                                    "/v1/messages",
                                    child_token,
                                    "child-dropped",
                                    stream=True,
                                )
                            except httpx.HTTPError:
                                return True
                            # Proxy ends an aborted SSE stream with an error event and no message_stop.
                            return (
                                resp.status_code == 200
                                and b"message_stop" not in resp.content
                            )

                        (
                            root_stream_resp,
                            root_json_resp,
                            child_stream_resp,
                            child_json_resp,
                            child_dropped_aborted,
                            plain_child_resp,
                        ) = await asyncio.gather(
                            call(
                                "/v1/messages", root_token, "root-stream", stream=True
                            ),
                            call(
                                "/v1/chat/completions",
                                root_token,
                                "root-json",
                                stream=False,
                            ),
                            call(
                                "/v1/messages",
                                child_token,
                                "child-stream",
                                stream=True,
                            ),
                            call(
                                "/v1/chat/completions",
                                child_token,
                                "child-json",
                                stream=False,
                            ),
                            call_dropped(),
                            call(
                                "/v1/messages",
                                plain_child_token,
                                "plain-child-stream",
                                stream=True,
                                model="subagent-fallback-model",
                            ),
                        )
                        assert all(
                            resp.status_code == 200
                            for resp in (
                                root_stream_resp,
                                root_json_resp,
                                child_stream_resp,
                                child_json_resp,
                                plain_child_resp,
                            )
                        )
                        assert child_dropped_aborted
            finally:
                await proxy.stop()

        assert child_retry_attempts == 2
        assert upstream_auths and all(
            auth == "Bearer byo-direct-key" for auth in upstream_auths
        )

        async with sessions() as db_session:

            async def session_usage(
                session_id: uuid.UUID,
            ) -> tuple[int, int, int, int, Decimal | None]:
                row = (
                    await db_session.execute(
                        select(
                            AgentSessionUsage.input_tokens,
                            AgentSessionUsage.output_tokens,
                            AgentSessionUsage.cache_read_tokens,
                            AgentSessionUsage.cache_write_tokens,
                            AgentSessionUsage.cost_usd,
                        ).where(AgentSessionUsage.session_id == session_id)
                    )
                ).one()
                return (row[0], row[1], row[2], row[3], row[4])

            root_rows = await _ledger(db_session, root_session.id)
            child_rows = await _ledger(db_session, child_session.id)
            plain_child_rows = await _ledger(db_session, plain_child_session.id)

            assert len(root_rows) == 2
            assert all(
                (
                    row.run_id,
                    row.agent_preset_id,
                    row.agent_preset_version_id,
                    row.service_id,
                )
                == (
                    root_run_id,
                    root_preset.preset_id,
                    root_preset.preset_version_id,
                    "tracecat-agent-executor",
                )
                for row in root_rows
            )
            assert await session_usage(root_session.id) == (
                50,
                25,
                0,
                0,
                Decimal("0.0001"),
            )

            assert len(child_rows) == 2
            assert all(
                (
                    row.run_id,
                    row.agent_preset_id,
                    row.agent_preset_version_id,
                    row.service_id,
                )
                == (
                    child_run_id,
                    child_preset.preset_id,
                    child_preset.preset_version_id,
                    "tracecat-agent-executor",
                )
                for row in child_rows
            )
            assert await session_usage(child_session.id) == (
                160,
                65,
                0,
                0,
                Decimal("0.00029"),
            )

            [plain_row] = plain_child_rows
            assert (
                plain_row.run_id,
                plain_row.agent_preset_id,
                plain_row.agent_preset_version_id,
                plain_row.service_id,
            ) == (plain_child_run_id, None, None, "tracecat-agent-executor")
            assert await session_usage(plain_child_session.id) == (
                15,
                5,
                0,
                0,
                Decimal("0.000025"),
            )
    finally:
        async with sessions() as db_session:
            await db_session.execute(
                delete(Workspace).where(Workspace.id == workspace_id)
            )
            await db_session.execute(
                delete(Organization).where(Organization.id == organization_id)
            )
            await db_session.commit()
        await engine.dispose()
