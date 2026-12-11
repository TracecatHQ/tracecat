"""Tests for core.notifications.send and its SDK client."""

from __future__ import annotations

import httpx
import orjson
import pytest
from tracecat_registry.sdk.client import TracecatClient


@pytest.mark.anyio
async def test_send_message_uses_exact_gateway_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "POST"
        assert (
            str(request.url) == "http://tracecat-action-gateway/internal/notifications"
        )
        assert orjson.loads(request.content) == {
            "title": "Case escalated",
            "user_ids": ["user-1"],
            "to_workspace": False,
            "link": "/workspaces/w/cases/c",
        }
        return httpx.Response(202, json={"status": "queued"})

    def create_transport(*, uds: str) -> httpx.MockTransport:
        assert uds == "/tmp/notifications-test.sock"
        return httpx.MockTransport(handle)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", create_transport)
    client = TracecatClient(action_gateway_socket="/tmp/notifications-test.sock")
    result = await client.notifications.send_message(
        title="Case escalated", link="/workspaces/w/cases/c", user_ids=["user-1"]
    )

    assert result == {"status": "queued"}
    assert len(requests) == 1
