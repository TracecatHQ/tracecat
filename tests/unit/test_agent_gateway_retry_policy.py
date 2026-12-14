"""Hermetic tests for the managed gateway's LiteLLM router retry policy."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable
from pathlib import Path
from typing import Literal

import httpx
import litellm
import pytest
import yaml
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.router import Router
from openai import APIError as OpenAIAPIError

# Importing gateway installs the outbound HTTP policy (Python httpx transport).
import tracecat.agent.gateway as _gateway  # noqa: F401


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("route", "model", "status", "expected_calls"),
    [
        ("messages", "anthropic/claude-sonnet-4-5", 429, 1),
        ("messages_stream", "anthropic/claude-sonnet-4-5", 429, 1),
        ("messages", "anthropic/claude-sonnet-4-5", 500, 3),
        ("messages", "anthropic/claude-sonnet-4-5", 503, 3),
        ("messages", "anthropic/claude-sonnet-4-5", 529, 3),
        ("completion", "openai/gpt-4o-mini", 429, 1),
        ("completion", "openai/gpt-4o-mini", 500, 3),
        ("responses_stream", "openai/gpt-4o-mini", 429, 1),
    ],
)
async def test_litellm_config_disables_only_rate_limit_retries(
    route: Literal["messages", "messages_stream", "completion", "responses_stream"],
    model: str,
    status: int,
    expected_calls: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = yaml.safe_load(
        (
            Path(__file__).resolve().parents[2] / "tracecat/agent/litellm_config.yaml"
        ).read_text(encoding="utf-8")
    )
    router = Router(
        model_list=config["model_list"], **(config.get("router_settings") or {})
    )
    calls = 0
    sleeps: list[float] = []

    async def fail_outbound(*args: object, **kwargs: object) -> httpx.Response:
        raise AssertionError("outbound network call escaped mock transport")

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if route == "responses_stream":
            payload = (
                b'event: response.failed\ndata: {"type":"response.failed",'
                b'"response":{"status":"failed","error":{"code":'
                b'"rate_limit_exceeded","message":"rate limited"}}}\n\n'
            )
            return httpx.Response(
                200,
                request=request,
                headers={"content-type": "text/event-stream"},
                content=payload,
            )
        headers = {"retry-after": "3"} if status == 429 else {}
        return httpx.Response(
            status,
            request=request,
            headers=headers,
            json={"error": {"type": "api_error", "message": f"status {status}"}},
        )

    mock_transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail_outbound)
    for attr in ("create_async_transport", "_create_async_transport"):
        monkeypatch.setattr(
            AsyncHTTPHandler, attr, staticmethod(lambda *a, **kw: mock_transport)
        )
    monkeypatch.setattr(
        AsyncHTTPHandler,
        "create_client",
        lambda self, *a, **kw: httpx.AsyncClient(transport=mock_transport),
    )
    real_sleep = asyncio.sleep

    async def record_sleep(delay: float, *args: object, **kwargs: object) -> None:
        if delay > 0:
            sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    litellm.in_memory_llm_clients_cache.flush_cache()
    handler = AsyncHTTPHandler()
    monkeypatch.setattr(litellm, "module_level_aclient", handler)
    try:
        with pytest.raises(OpenAIAPIError):
            if route == "messages":
                await router.aanthropic_messages(
                    model=model,
                    messages=[{"role": "user", "content": "synthetic prompt"}],
                    max_tokens=10,
                    api_key="synthetic-key",
                    api_base="https://synthetic.invalid",
                )
            elif route == "messages_stream":
                stream = await router.aanthropic_messages(
                    model=model,
                    messages=[{"role": "user", "content": "synthetic prompt"}],
                    max_tokens=10,
                    stream=True,
                    api_key="synthetic-key",
                    api_base="https://synthetic.invalid",
                )
                assert isinstance(stream, AsyncIterable)
                async for _ in stream:
                    pass
            elif route == "responses_stream":
                stream = await router.aresponses(
                    model=model,
                    input="synthetic prompt",
                    stream=True,
                    api_key="synthetic-key",
                    api_base="https://synthetic.invalid",
                )
                assert isinstance(stream, AsyncIterable)
                async for _ in stream:
                    pass
            else:
                await router.acompletion(
                    model=model,
                    messages=[{"role": "user", "content": "synthetic prompt"}],
                    api_key="synthetic-key",
                    api_base="https://synthetic.invalid",
                )
    finally:
        await handler.close()
        litellm.in_memory_llm_clients_cache.flush_cache()

    assert calls == expected_calls
    if status == 429:
        assert sleeps == []
