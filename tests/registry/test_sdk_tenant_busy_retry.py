from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import httpx
import pytest
from tracecat_registry.sdk import client as sdk_client
from tracecat_registry.sdk.client import (
    DB_CONNECTION_LOST_ERROR_CODE,
    TENANT_BUSY_ERROR_CODE,
    TracecatClient,
    _retry_after_seconds,
)
from tracecat_registry.sdk.exceptions import TracecatAPIError

from tracecat.api import common as api_common
from tracecat.executor.action_gateway import db_gate

pytestmark = pytest.mark.anyio


def _tenant_busy() -> httpx.Response:
    return httpx.Response(
        503,
        headers={"Retry-After": "1"},
        json={"detail": {"code": TENANT_BUSY_ERROR_CODE, "message": "busy"}},
    )


def _client_with(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[httpx.Request], httpx.Response],
) -> tuple[TracecatClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return respond(request)

    client = TracecatClient(
        action_gateway_socket="/tmp/action-gateway.sock", token="t", workspace_id="w"
    )
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        client,
        "_request_url_and_transport",
        lambda path: (f"http://tracecat-action-gateway/internal{path}", transport),
    )
    # Sleep 0 s between retries.
    monkeypatch.setattr(sdk_client, "TENANT_BUSY_MIN_RETRY_AFTER_SECONDS", 0.0)
    monkeypatch.setattr(sdk_client, "TENANT_BUSY_MAX_RETRY_AFTER_SECONDS", 0.0)
    monkeypatch.setattr(sdk_client, "DB_CONNECTION_LOST_MIN_RETRY_SECONDS", 0.0)
    monkeypatch.setattr(sdk_client, "DB_CONNECTION_LOST_MAX_RETRY_SECONDS", 0.0)
    return client, requests


def _connection_lost() -> httpx.Response:
    return httpx.Response(
        503,
        headers={"Retry-After": "1"},
        json={"detail": {"code": DB_CONNECTION_LOST_ERROR_CODE, "message": "lost"}},
    )


def test_sdk_and_gateway_share_the_error_code() -> None:
    assert TENANT_BUSY_ERROR_CODE == db_gate.TENANT_BUSY_ERROR_CODE
    assert DB_CONNECTION_LOST_ERROR_CODE == api_common.DB_CONNECTION_LOST_ERROR_CODE


async def test_connection_lost_get_is_retried_once_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [_connection_lost(), httpx.Response(200, json={"ok": 1})]
    client, requests = _client_with(monkeypatch, lambda _: responses.pop(0))

    assert await client.get("/cases/c1") == {"ok": 1}
    assert len(requests) == 2


async def test_connection_lost_retry_waits_a_jittered_second_or_two(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [_connection_lost(), httpx.Response(200, json={"ok": 1})]
    client, _ = _client_with(monkeypatch, lambda _: responses.pop(0))
    # Restore the real bounds; the helper zeroes them.
    monkeypatch.setattr(sdk_client, "DB_CONNECTION_LOST_MIN_RETRY_SECONDS", 1.0)
    monkeypatch.setattr(sdk_client, "DB_CONNECTION_LOST_MAX_RETRY_SECONDS", 2.0)
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def record_sleep(delay: float) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    assert await client.get("/cases/c1") == {"ok": 1}
    assert len(delays) == 1
    assert 1.0 <= delays[0] <= 2.0


async def test_connection_lost_get_is_retried_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, requests = _client_with(monkeypatch, lambda _: _connection_lost())

    with pytest.raises(TracecatAPIError) as exc_info:
        await client.get("/cases/c1")

    assert len(requests) == 2
    assert exc_info.value.status_code == 503


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_connection_lost_write_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    client, requests = _client_with(monkeypatch, lambda _: _connection_lost())

    with pytest.raises(TracecatAPIError):
        await client.request(method, "/cases", json={"a": 1})

    assert len(requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(503, text="upstream down"), id="non-json-503"),
        pytest.param(
            httpx.Response(503, json={"detail": "unavailable"}), id="uncoded-503"
        ),
        pytest.param(
            httpx.Response(
                500, json={"detail": {"code": DB_CONNECTION_LOST_ERROR_CODE}}
            ),
            id="code-on-500",
        ),
    ],
)
async def test_get_is_not_retried_on_other_errors(
    monkeypatch: pytest.MonkeyPatch,
    response: httpx.Response,
) -> None:
    client, requests = _client_with(monkeypatch, lambda _: response)

    with pytest.raises(TracecatAPIError):
        await client.get("/cases/c1")

    assert len(requests) == 1


async def test_tenant_busy_still_retries_after_a_connection_lost_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        _connection_lost(),
        _tenant_busy(),
        _tenant_busy(),
        httpx.Response(200, json={"ok": 1}),
    ]
    client, requests = _client_with(monkeypatch, lambda _: responses.pop(0))

    assert await client.get("/cases/c1") == {"ok": 1}
    assert len(requests) == 4


async def test_tenant_busy_is_retried_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [_tenant_busy(), _tenant_busy(), httpx.Response(200, json={"ok": 1})]
    client, requests = _client_with(monkeypatch, lambda _: responses.pop(0))

    result = await client.post("/tables/rows", json={"a": 1})

    assert result == {"ok": 1}
    assert len(requests) == 3
    assert len({request.content for request in requests}) == 1


async def test_tenant_busy_backoff_honours_retry_after_and_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def busy(retry_after: str) -> httpx.Response:
        return httpx.Response(
            503,
            headers={"Retry-After": retry_after},
            json={"detail": {"code": TENANT_BUSY_ERROR_CODE}},
        )

    responses = [
        busy("2"),
        busy("600"),
        busy("2"),
        httpx.Response(200, json={"ok": 1}),
    ]
    client, _ = _client_with(monkeypatch, lambda _: responses.pop(0))
    # Restore the real bounds; the helper zeroes them.
    monkeypatch.setattr(sdk_client, "TENANT_BUSY_MIN_RETRY_AFTER_SECONDS", 1.0)
    monkeypatch.setattr(sdk_client, "TENANT_BUSY_MAX_RETRY_AFTER_SECONDS", 10.0)
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def record_sleep(delay: float) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    assert await client.post("/tables/rows", json={"a": 1}) == {"ok": 1}
    # First retry: exactly Retry-After. Second: 600 s capped at 10 s. Third:
    # jittered between Retry-After and a doubled ceiling (2 x 2^2 = 8 s).
    assert delays[:2] == [2.0, 10.0]
    assert 2.0 <= delays[2] <= 8.0


async def test_tenant_busy_is_retried_without_a_count_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Far past the old limit of 3 retries: accepted work never fails for
    # capacity; only the action's own timeout ends the wait.
    responses = [_tenant_busy() for _ in range(50)]
    responses.append(httpx.Response(200, json={"ok": 1}))
    client, requests = _client_with(monkeypatch, lambda _: responses.pop(0))

    assert await client.post("/tables/rows", json={"a": 1}) == {"ok": 1}
    assert len(requests) == 51


async def test_tenant_busy_wait_can_be_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, requests = _client_with(monkeypatch, lambda _: _tenant_busy())

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await client.post("/tables/rows", json={"a": 1})
    assert len(requests) > 1


async def test_long_tenant_busy_wait_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    responses = [_tenant_busy(), _tenant_busy(), httpx.Response(200, json={"ok": 1})]
    client, _ = _client_with(monkeypatch, lambda _: responses.pop(0))
    # Log from the first refusal, then not again within the interval.
    monkeypatch.setattr(sdk_client, "TENANT_BUSY_FIRST_LOG_SECONDS", 0.0)

    with caplog.at_level(logging.WARNING, logger="tracecat_registry"):
        await client.post("/tables/rows", json={"a": 1})

    warnings = [r for r in caplog.records if r.name == "tracecat_registry"]
    assert len(warnings) == 1
    assert "still retrying POST /tables/rows" in warnings[0].getMessage()


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(
            httpx.Response(503, json={"detail": "Service unavailable"}),
            id="plain-503",
        ),
        pytest.param(
            httpx.Response(
                503,
                headers={"Retry-After": "1"},
                json={"detail": {"code": "auth_database_unavailable"}},
            ),
            id="other-coded-503",
        ),
        pytest.param(
            httpx.Response(500, json={"detail": {"code": TENANT_BUSY_ERROR_CODE}}),
            id="code-on-500",
        ),
        pytest.param(httpx.Response(503, text="upstream down"), id="non-json-503"),
    ],
)
async def test_other_errors_are_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    response: httpx.Response,
) -> None:
    client, requests = _client_with(monkeypatch, lambda _: response)

    with pytest.raises(TracecatAPIError) as exc_info:
        await client.post("/tables/rows", json={"a": 1})

    assert len(requests) == 1
    assert exc_info.value.status_code == response.status_code


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        pytest.param("2", 2.0, id="seconds"),
        pytest.param(None, 1.0, id="missing"),
        pytest.param("soon", 1.0, id="unparseable"),
        pytest.param("nan", 1.0, id="nan"),
        pytest.param("inf", 1.0, id="inf"),
        pytest.param("600", 10.0, id="capped"),
        pytest.param("-5", 1.0, id="negative"),
        pytest.param("0", 1.0, id="zero"),
    ],
)
def test_retry_after_is_bounded(header: str | None, expected: float) -> None:
    headers = {} if header is None else {"Retry-After": header}
    assert _retry_after_seconds(httpx.Response(503, headers=headers)) == expected
