"""Each LLM call lands in the usage ledger exactly once, from the gateway, the proxy or llm.py."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx
import orjson
import pytest
from litellm.caching.dual_cache import DualCache
from litellm.proxy._types import UserAPIKeyAuth
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.unit.test_agent_gateway import _make_request
from tests.unit.test_agent_llm_proxy import (
    _direct_plan,
    _forward,
    _request,
    _routing_plan,
)
from tracecat.agent import llm as llm_module
from tracecat.agent import metrics as agent_metrics
from tracecat.agent.catalog.enums import CatalogMatchSource
from tracecat.agent.gateway import TracecatCallbackHandler, user_api_key_auth
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.sandbox.llm_proxy import LLMRoute
from tracecat.agent.sandbox.llm_usage_meter import (
    LLMUsageMeter,
    prepare_metered_request,
)
from tracecat.agent.session.auto_title import AUTO_TITLE_SERVICE_ID
from tracecat.agent.tokens import LLMRouteClaim, mint_llm_token, verify_llm_token
from tracecat.agent.usage import service as usage_service
from tracecat.agent.usage.parsers import (
    usage_from_chat_completions,
    usage_from_messages,
    usage_from_responses,
)
from tracecat.agent.usage.pricing import cost_at_catalog_rates
from tracecat.agent.usage.service import record_llm_usage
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
    matched_model_id: str | None = None,
    match_source: str | None = None,
) -> AgentCatalog:
    row = AgentCatalog(
        organization_id=organization_id,
        model_provider=model_provider,
        model_name=f"model-{uuid.uuid4()}",
        model_metadata=metadata,
        matched_model_id=matched_model_id,
        match_source=match_source,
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
    (
        "model_provider",
        "metadata",
        "org_owned",
        "matched_model_id",
        "match_source",
        "expected_cost",
    ),
    [
        pytest.param(
            "openai",
            _LIST,
            False,
            None,
            None,
            Decimal("0.001"),
            id="platform-row",
        ),
        pytest.param(
            "bedrock",
            {"model_id": "anthropic.claude-sonnet-4-5-20250929-v1:0"},
            True,
            "amazon-bedrock|anthropic/claude-sonnet-4-5-20250929|anthropic.claude-sonnet-4-5-20250929-v1:0",
            "auto",
            Decimal("0.0033"),
            id="org-cloud-row-with-stored-match",
        ),
        pytest.param(
            "bedrock",
            _LIST,
            True,
            None,
            None,
            None,
            id="org-cloud-row-ignores-frozen-metadata-rates-without-match",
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
    matched_model_id: str | None,
    match_source: str | None,
    expected_cost: Decimal | None,
) -> None:
    catalog = await _catalog(
        session,
        metadata,
        model_provider=model_provider,
        organization_id=svc_workspace.organization_id if org_owned else None,
        matched_model_id=matched_model_id,
        match_source=match_source,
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


def test_parsers_extract_and_clamp_reasoning_tokens() -> None:
    chat = usage_from_chat_completions(
        {
            "prompt_tokens": 100,
            "completion_tokens": 80,
            "completion_tokens_details": {"reasoning_tokens": 50},
        }
    )
    assert (chat.output_tokens, chat.reasoning_tokens) == (80, 50)

    chat_clamped = usage_from_chat_completions(
        {
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "completion_tokens_details": {"reasoning_tokens": 99},
        }
    )
    assert (chat_clamped.output_tokens, chat_clamped.reasoning_tokens) == (40, 40)

    responses = usage_from_responses(
        {
            "input_tokens": 100,
            "output_tokens": 60,
            "output_tokens_details": {"reasoning_tokens": 25},
        }
    )
    assert (responses.output_tokens, responses.reasoning_tokens) == (60, 25)

    responses_clamped = usage_from_responses(
        {
            "input_tokens": 100,
            "output_tokens": 20,
            "output_tokens_details": {"reasoning_tokens": 50},
        }
    )
    assert (responses_clamped.output_tokens, responses_clamped.reasoning_tokens) == (
        20,
        20,
    )

    anthropic = usage_from_messages({"input_tokens": 100, "output_tokens": 60})
    assert (anthropic.output_tokens, anthropic.reasoning_tokens) == (60, 0)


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


_ROOT_PRESET = AgentPresetVersionRef(
    preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
)
_CHILD_PRESET = AgentPresetVersionRef(
    preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
)


async def _forward_direct_messages(
    tmp_path: Path,
    *,
    catalog_id: uuid.UUID,
    token: str,
    root_attribution: LLMUsageAttribution,
    subagent_presets: dict[str, AgentPresetVersionRef],
    upstream_model_name: str | None = None,
) -> None:
    plan = _routing_plan(
        direct_routes={
            "direct-model": LLMRoute(
                base_url="https://provider.example",
                model_provider="openai",
                catalog_id=catalog_id,
                upstream_model_name=upstream_model_name,
            )
        }
    )
    await _forward(
        tmp_path,
        lambda _: httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=_MESSAGES_STREAM
        ),
        _request(
            {"model": "direct-model", "stream": True},
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        ),
        routing_plan=plan,
        usage_attribution=root_attribution,
        subagent_presets=subagent_presets,
    )


async def _session_totals(
    session: AsyncSession, session_id: uuid.UUID
) -> tuple[int, int, int, int, Decimal]:
    return tuple(
        (
            await session.execute(
                select(
                    AgentSessionUsage.input_tokens,
                    AgentSessionUsage.output_tokens,
                    AgentSessionUsage.cache_read_tokens,
                    AgentSessionUsage.cache_write_tokens,
                    AgentSessionUsage.cost_usd,
                ).where(AgentSessionUsage.session_id == session_id)
            )
        ).one()
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("subagent_presets", "upstream_model_name", "expected_preset"),
    [
        pytest.param({}, None, _ROOT_PRESET, id="root"),
        pytest.param(
            {"direct-model": _SUBAGENT_PRESET},
            "subagent-model",
            _SUBAGENT_PRESET,
            id="subagent",
        ),
    ],
)
async def test_proxy_ledger_row_carries_attribution_and_subagent_preset(
    tmp_path: Path,
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    subagent_presets: dict[str, AgentPresetVersionRef],
    upstream_model_name: str | None,
    expected_preset: AgentPresetVersionRef,
) -> None:
    catalog = await _catalog(session, _LIST)
    attribution = LLMUsageAttribution(
        session_id=mock_agent_session.id,
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        run_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        agent_preset_id=_ROOT_PRESET.preset_id,
        agent_preset_version_id=_ROOT_PRESET.preset_version_id,
        entity_type="workflow",
        entity_id=uuid.uuid4(),
    )
    expected_model = upstream_model_name or "direct-model"
    token = mint_llm_token(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        session_id=mock_agent_session.id,
        model="direct-model",
        provider="openai",
        routes={
            request_model: LLMRouteClaim(
                model=expected_model, provider="openai", agent_preset=preset
            )
            for request_model, preset in subagent_presets.items()
        }
        or None,
        usage=LLMUsageClaim(
            run_id=attribution.run_id,
            user_id=attribution.user_id,
            agent_preset_id=_ROOT_PRESET.preset_id,
            agent_preset_version_id=_ROOT_PRESET.preset_version_id,
            entity_type="workflow",
            entity_id=attribution.entity_id,
        ),
    )

    await _forward_direct_messages(
        tmp_path,
        catalog_id=catalog.id,
        token=token,
        root_attribution=attribution,
        subagent_presets=subagent_presets,
        upstream_model_name=upstream_model_name,
    )

    [row] = await _ledger(session, mock_agent_session.id)
    assert _identifiers(row) == {
        "organization_id": svc_workspace.organization_id,
        "workspace_id": svc_workspace.id,
        "run_id": attribution.run_id,
        "user_id": attribution.user_id,
        "agent_preset_id": expected_preset.preset_id,
        "agent_preset_version_id": expected_preset.preset_version_id,
        "entity_type": "workflow",
        "entity_id": attribution.entity_id,
        "model_provider": "openai",
        "model_name": expected_model,
        "catalog_id": catalog.id,
        "service_id": "tracecat-agent-executor",
    }
    assert await _session_totals(session, mock_agent_session.id) == (
        50,
        30,
        20,
        10,
        Decimal("0.00014"),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "child_preset",
    [
        pytest.param(_CHILD_PRESET, id="child-token"),
        pytest.param(None, id="preset-less-child"),
    ],
)
async def test_proxy_child_token_writes_child_ledger_row_and_totals(
    tmp_path: Path,
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
    child_preset: AgentPresetVersionRef | None,
) -> None:
    catalog = await _catalog(session, _LIST)
    root_attribution = LLMUsageAttribution(
        session_id=mock_agent_session.id,
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        run_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        agent_preset_id=_ROOT_PRESET.preset_id,
        agent_preset_version_id=_ROOT_PRESET.preset_version_id,
        entity_type="workflow",
        entity_id=uuid.uuid4(),
    )
    child_session = AgentSession(
        title="Child direct session",
        workspace_id=svc_workspace.id,
        entity_type="workflow",
        entity_id=root_attribution.entity_id,
        spawned_by_session_id=mock_agent_session.id,
    )
    session.add(child_session)
    await session.commit()
    child_run_id = uuid.uuid4()
    token = mint_llm_token(
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        session_id=child_session.id,
        model="direct-model",
        provider="openai",
        usage=LLMUsageClaim(
            run_id=child_run_id,
            user_id=root_attribution.user_id,
            agent_preset_id=child_preset.preset_id if child_preset else None,
            agent_preset_version_id=(
                child_preset.preset_version_id if child_preset else None
            ),
            entity_type="workflow",
            entity_id=root_attribution.entity_id,
        ),
    )

    await _forward_direct_messages(
        tmp_path,
        catalog_id=catalog.id,
        token=token,
        root_attribution=root_attribution,
        subagent_presets={"direct-model": _SUBAGENT_PRESET},
    )

    [row] = await _ledger(session, child_session.id)
    assert _identifiers(row) == {
        "organization_id": svc_workspace.organization_id,
        "workspace_id": svc_workspace.id,
        "run_id": child_run_id,
        "user_id": root_attribution.user_id,
        "agent_preset_id": child_preset.preset_id if child_preset else None,
        "agent_preset_version_id": (
            child_preset.preset_version_id if child_preset else None
        ),
        "entity_type": "workflow",
        "entity_id": root_attribution.entity_id,
        "model_provider": "openai",
        "model_name": "direct-model",
        "catalog_id": catalog.id,
        "service_id": "tracecat-agent-executor",
    }
    assert await _session_totals(session, child_session.id) == (
        50,
        30,
        20,
        10,
        Decimal("0.00014"),
    )
    assert await _ledger(session, mock_agent_session.id) == []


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
async def test_custom_model_match_pricing_lifecycle_and_provider_rates(
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
) -> None:
    """Confirmed custom matches price calls at provider rates (including long-context tiers);
    unconfirmed suggestions and cleared matches record no cost without altering past rows.
    """
    from tracecat.agent.catalog.snapshot import resolve_match_target_profile

    openai_profile = resolve_match_target_profile("openai:gpt-5.4")
    bedrock_profile = resolve_match_target_profile("amazon-bedrock:openai.gpt-5.4")
    assert openai_profile is not None and openai_profile.price is not None
    assert bedrock_profile is not None and bedrock_profile.price is not None
    assert openai_profile.price != bedrock_profile.price

    org_id = svc_workspace.organization_id
    attribution = LLMUsageAttribution(
        organization_id=org_id,
        workspace_id=svc_workspace.id,
        session_id=mock_agent_session.id,
    )

    # 1. Unmatched custom row (even with server-supplied rate keys in metadata)
    #    records cost_usd=None until a match is stored.
    custom_row = AgentCatalog(
        organization_id=org_id,
        model_provider="custom-model-provider",
        model_name="claude-sonnet-4-6",
        model_metadata={
            "id": "claude-sonnet-4-6",
            "max_model_len": 400_000,
            "input_cost_per_token": 0.5,
            "output_cost_per_token": 0.5,
        },
        matched_model_id=None,
        match_source=None,
    )
    session.add(custom_row)
    await session.commit()

    target = LLMCallTarget(
        catalog_id=custom_row.id,
        model_provider=custom_row.model_provider,
        model_name=custom_row.model_name,
    )
    base_usage = LLMUsage(input_tokens=1_000, output_tokens=500)
    long_usage = LLMUsage(input_tokens=280_000, output_tokens=1_000)

    await record_llm_usage(
        service_id="tracecat-agent-executor",
        attribution=attribution,
        target=target,
        usage=base_usage,
    )
    [unmatched_event] = await _ledger(session, mock_agent_session.id)
    assert unmatched_event.cost_usd is None

    # 2. Stored match (openai:gpt-5.4) prices both base tier and long-context tier (>272k).
    custom_row.matched_model_id = openai_profile.stored_override_key
    custom_row.match_source = CatalogMatchSource.USER
    await session.commit()

    await record_llm_usage(
        service_id="tracecat-agent-executor",
        attribution=attribution,
        target=target,
        usage=base_usage,
    )
    await record_llm_usage(
        service_id="tracecat-agent-executor",
        attribution=attribution,
        target=target,
        usage=long_usage,
    )
    events = await _ledger(session, mock_agent_session.id)
    assert len(events) == 3
    openai_base_cost = events[1].cost_usd
    openai_long_cost = events[2].cost_usd
    assert openai_base_cost == cost_at_catalog_rates(base_usage, openai_profile.price)
    assert openai_long_cost == cost_at_catalog_rates(long_usage, openai_profile.price)
    assert openai_base_cost is not None and openai_long_cost is not None

    # 3. Changing match to another provider for the same base model (amazon-bedrock:openai.gpt-5.4)
    #    re-prices new calls at Bedrock rates while leaving past ledger rows unchanged.
    custom_row.matched_model_id = bedrock_profile.match_id
    await session.commit()

    await record_llm_usage(
        service_id="tracecat-agent-executor",
        attribution=attribution,
        target=target,
        usage=base_usage,
    )
    await record_llm_usage(
        service_id="tracecat-agent-executor",
        attribution=attribution,
        target=target,
        usage=long_usage,
    )
    events = await _ledger(session, mock_agent_session.id)
    assert len(events) == 5
    bedrock_base_cost = events[3].cost_usd
    bedrock_long_cost = events[4].cost_usd
    assert bedrock_base_cost == cost_at_catalog_rates(base_usage, bedrock_profile.price)
    assert bedrock_long_cost == cost_at_catalog_rates(long_usage, bedrock_profile.price)
    assert bedrock_base_cost != openai_base_cost
    assert bedrock_long_cost != openai_long_cost
    # Past rows unchanged.
    assert events[0].cost_usd is None
    assert events[1].cost_usd == openai_base_cost
    assert events[2].cost_usd == openai_long_cost

    # 4. Clearing the match stops pricing new calls while keeping past ledger rows intact.
    custom_row.matched_model_id = None
    custom_row.match_source = CatalogMatchSource.USER
    await session.commit()

    await record_llm_usage(
        service_id="tracecat-agent-executor",
        attribution=attribution,
        target=target,
        usage=base_usage,
    )
    events = await _ledger(session, mock_agent_session.id)
    assert len(events) == 6
    assert events[5].cost_usd is None
    assert events[1].cost_usd == openai_base_cost
    assert events[3].cost_usd == bedrock_base_cost


@pytest.mark.anyio
async def test_same_base_model_different_provider_entries_price_differently(
    session: AsyncSession,
    svc_workspace: Workspace,
    recorder_uses_test_session: None,
    mock_agent_session: AgentSession,
) -> None:
    """Two custom rows matched to different providers of the same base model record distinct costs."""
    from tracecat.agent.catalog.snapshot import resolve_match_target_profile

    deepinfra_profile = resolve_match_target_profile("deepinfra:Qwen/Qwen3-32B")
    bedrock_profile = resolve_match_target_profile("amazon-bedrock:qwen.qwen3-32b-v1:0")
    assert deepinfra_profile is not None and deepinfra_profile.price is not None
    assert bedrock_profile is not None and bedrock_profile.price is not None

    org_id = svc_workspace.organization_id
    deepinfra_row = AgentCatalog(
        organization_id=org_id,
        model_provider="custom-model-provider",
        model_name="qwen3-deepinfra",
        model_metadata={"id": "qwen3-deepinfra"},
        matched_model_id=deepinfra_profile.stored_override_key,
        match_source="user",
    )
    bedrock_row = AgentCatalog(
        organization_id=org_id,
        model_provider="custom-model-provider",
        model_name="qwen3-bedrock",
        model_metadata={"id": "qwen3-bedrock"},
        matched_model_id=bedrock_profile.stored_override_key,
        match_source="user",
    )
    session.add_all([deepinfra_row, bedrock_row])
    await session.commit()

    attribution = LLMUsageAttribution(
        organization_id=org_id,
        workspace_id=svc_workspace.id,
        session_id=mock_agent_session.id,
    )
    usage = LLMUsage(input_tokens=10_000, output_tokens=2_000)

    await record_llm_usage(
        service_id="tracecat-agent-executor",
        attribution=attribution,
        target=LLMCallTarget(
            catalog_id=deepinfra_row.id,
            model_provider=deepinfra_row.model_provider,
            model_name=deepinfra_row.model_name,
        ),
        usage=usage,
    )
    await record_llm_usage(
        service_id="tracecat-agent-executor",
        attribution=attribution,
        target=LLMCallTarget(
            catalog_id=bedrock_row.id,
            model_provider=bedrock_row.model_provider,
            model_name=bedrock_row.model_name,
        ),
        usage=usage,
    )

    events = await _ledger(session, mock_agent_session.id)
    assert len(events) == 2
    assert events[0].cost_usd == cost_at_catalog_rates(usage, deepinfra_profile.price)
    assert events[1].cost_usd == cost_at_catalog_rates(usage, bedrock_profile.price)
    assert events[0].cost_usd != events[1].cost_usd
