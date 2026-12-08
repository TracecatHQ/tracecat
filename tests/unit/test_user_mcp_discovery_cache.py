"""Tests for the single-flight TTL cache for raw HTTP user-MCP discovery."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from unittest.mock import AsyncMock

import httpx
import pytest

from tracecat.agent.common.exceptions import (
    UserMCPDiscoveryAuthError,
    UserMCPDiscoveryBudgetExceededError,
)
from tracecat.agent.common.types import MCPHttpServerConfig, MCPToolDefinition
from tracecat.agent.mcp import user_client
from tracecat.agent.mcp.discovery_cache import (
    USER_MCP_DISCOVERY_CACHE,
    SharedDiscoveryError,
    UserMCPDiscoveryCache,
    UserMCPDiscoveryCacheKey,
    build_user_mcp_discovery_cache_key,
    compute_headers_digest,
)
from tracecat.agent.mcp.user_client import UserMCPClient, discover_user_mcp_tools


def _server_config(
    *,
    name: str = "jira",
    url: str = "https://mcp.example.test/v1",
    transport: Literal["http", "sse"] = "http",
    tunnel_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> MCPHttpServerConfig:
    cfg: MCPHttpServerConfig = {
        "type": "http",
        "name": name,
        "url": url,
        "transport": transport,
    }
    if tunnel_id is not None:
        cfg["tunnel_id"] = tunnel_id
    if headers is not None:
        cfg["headers"] = headers
    return cfg


def _make_key(
    *,
    workspace_id: uuid.UUID | None = None,
    integration_id: uuid.UUID | None = None,
    updated_at: datetime | None = datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    tunnel_id: str | None = None,
    server_name: str = "jira",
    url: str = "https://mcp.example.test/v1",
    transport: Literal["http", "sse"] = "http",
    headers: dict[str, str] | None = None,
) -> UserMCPDiscoveryCacheKey:
    return build_user_mcp_discovery_cache_key(
        workspace_id=workspace_id,
        integration_id=integration_id or uuid.uuid4(),
        updated_at=updated_at,
        config=_server_config(
            name=server_name,
            url=url,
            transport=transport,
            tunnel_id=tunnel_id,
            headers=headers,
        ),
    )


def _tool_defs(server_name: str, *tool_names: str) -> dict[str, MCPToolDefinition]:
    return {
        f"mcp__{server_name}__{tool_name}": MCPToolDefinition(
            name=f"mcp__{server_name}__{tool_name}",
            description=f"{tool_name} description",
            parameters_json_schema={
                "type": "object",
                "properties": {"q": {"type": "string"}},
            },
        )
        for tool_name in tool_names
    }


@pytest.mark.parametrize(
    ("mutated_field", "overrides"),
    [
        ("workspace_id", {"workspace_id": uuid.uuid4()}),
        ("integration_id", {"integration_id": uuid.uuid4()}),
        ("updated_at", {"updated_at": datetime(2026, 12, 1, 12, 1, tzinfo=UTC)}),
        ("tunnel_id", {"tunnel_id": str(uuid.uuid4())}),
        ("server_name", {"server_name": "jira_alt"}),
        ("url", {"url": "https://other.example.test/v1"}),
        ("transport", {"transport": "sse"}),
        ("headers", {"headers": {"Authorization": "Bearer rotated-token"}}),
    ],
)
@pytest.mark.anyio
async def test_each_key_input_change_causes_cache_miss(
    mutated_field: str,
    overrides: dict[str, Any],
) -> None:
    """Changing any cache key input forces a miss (no cross-tenant/credential reuse)."""
    del mutated_field
    cache = UserMCPDiscoveryCache(ttl_seconds=90.0, max_size=16)
    base_kwargs: dict[str, Any] = {
        "workspace_id": uuid.uuid4(),
        "integration_id": uuid.uuid4(),
        "updated_at": datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        "tunnel_id": str(uuid.uuid4()),
        "server_name": "jira",
        "url": "https://mcp.example.test/v1",
        "transport": "http",
        "headers": {"Authorization": "Bearer initial-token"},
    }
    key_a = _make_key(**base_kwargs)
    key_b = _make_key(**{**base_kwargs, **overrides})
    assert key_a != key_b

    calls = 0

    async def fetch() -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        return _tool_defs("jira", f"call_{calls}")

    res_a = await cache.get_or_discover(key_a, fetch)
    res_b = await cache.get_or_discover(key_b, fetch)
    assert calls == 2
    assert set(res_a) == {"mcp__jira__call_1"}
    assert set(res_b) == {"mcp__jira__call_2"}


def test_headers_digest_normalizes_case_and_order_and_never_stores_secrets() -> None:
    secret = "Bearer super-secret-synthetic-token-value"
    d1 = compute_headers_digest({"Authorization": secret, "X-Tenant": "acme"})
    d2 = compute_headers_digest({"x-tenant": "acme", "authorization": secret})
    assert d1 == d2
    assert secret.encode() not in d1

    key = _make_key(
        workspace_id=uuid.uuid4(),
        headers={"Authorization": secret},
    )
    assert secret not in repr(key)


@pytest.mark.anyio
async def test_ttl_expiry_lru_bound_and_mutation_isolation() -> None:
    now = [100.0]
    cache = UserMCPDiscoveryCache(ttl_seconds=90.0, max_size=2, clock=lambda: now[0])
    ws = uuid.uuid4()
    k1 = _make_key(workspace_id=ws, server_name="s1")
    k2 = _make_key(workspace_id=ws, server_name="s2")
    k3 = _make_key(workspace_id=ws, server_name="s3")

    calls = 0

    async def fetch() -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        return _tool_defs("s1", f"v{calls}")

    first = await cache.get_or_discover(k1, fetch)
    # Caller mutation must not leak into cached schemas.
    first["mcp__s1__v1"].parameters_json_schema["properties"]["mutated"] = True
    cached = cache.get(k1)
    assert cached is not None
    assert "mutated" not in cached["mcp__s1__v1"].parameters_json_schema["properties"]

    await cache.get_or_discover(k2, AsyncMock(return_value=_tool_defs("s2", "t")))
    # Touch k1 so k2 is LRU-evicted when k3 is inserted.
    assert cache.get(k1) is not None
    await cache.get_or_discover(k3, AsyncMock(return_value=_tool_defs("s3", "t")))
    assert len(cache) == 2
    assert cache.get(k2) is None
    assert cache.get(k1) is not None

    # Advancing past the 90 s TTL expires k1 and triggers a fresh fetch.
    now[0] += 91.0
    refreshed = await cache.get_or_discover(k1, fetch)
    assert calls == 2
    assert set(refreshed) == {"mcp__s1__v2"}


@pytest.mark.anyio
async def test_oversized_entry_is_returned_but_not_cached() -> None:
    """Listings exceeding max_entry_bytes are returned to callers but skipped from TTL storage."""
    cache = UserMCPDiscoveryCache(ttl_seconds=90.0, max_size=16, max_entry_bytes=512)
    key = _make_key(workspace_id=uuid.uuid4(), server_name="huge")
    oversized = {
        "mcp__huge__big": MCPToolDefinition(
            name="mcp__huge__big",
            description="x" * 2_000,
            parameters_json_schema={"type": "object"},
        )
    }
    calls = 0

    async def fetch() -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        return oversized

    first = await cache.get_or_discover(key, fetch)
    assert set(first) == {"mcp__huge__big"}
    assert len(cache) == 0
    assert cache.get(key) is None

    second = await cache.get_or_discover(key, fetch)
    assert calls == 2
    assert set(second) == {"mcp__huge__big"}
    assert len(cache) == 0


@pytest.mark.anyio
async def test_errors_not_cached_per_waiter_wrapper_and_cancelled_leader_replaced() -> (
    None
):
    cache = UserMCPDiscoveryCache(ttl_seconds=90.0, max_size=16)
    key = _make_key(workspace_id=uuid.uuid4(), server_name="flaky")

    # 1. Leader fails: waiters get distinct SharedDiscoveryError wrappers,
    #    nothing is cached, and the next caller retries fresh.
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fail_once() -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            raise RuntimeError("upstream down")
        return _tool_defs("flaky", "recovered")

    tasks = [
        asyncio.create_task(cache.get_or_discover(key, fail_once)) for _ in range(3)
    ]
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)

    assert calls == 1
    assert all(isinstance(r, RuntimeError) for r in results)
    assert len({id(r) for r in results}) == len(results)
    assert sum(isinstance(r, SharedDiscoveryError) for r in results) == 2
    assert len(cache) == 0

    recovered = await cache.get_or_discover(key, fail_once)
    assert calls == 2
    assert set(recovered) == {"mcp__flaky__recovered"}

    # 2. Cancelled leader is replaced cleanly by a waiting peer.
    cancel_key = _make_key(workspace_id=uuid.uuid4(), server_name="cancel")
    c_started = asyncio.Event()
    c_calls = 0

    async def cancel_then_succeed() -> dict[str, MCPToolDefinition]:
        nonlocal c_calls
        c_calls += 1
        if c_calls == 1:
            c_started.set()
            await asyncio.Event().wait()
        return _tool_defs("cancel", "ok")

    leader = asyncio.create_task(cache.get_or_discover(cancel_key, cancel_then_succeed))
    await asyncio.wait_for(c_started.wait(), timeout=1.0)
    waiter = asyncio.create_task(cache.get_or_discover(cancel_key, cancel_then_succeed))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert set(await waiter) == {"mcp__cancel__ok"}
    assert c_calls == 2


@pytest.mark.anyio
async def test_empty_listing_cached_only_on_real_empty_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = UserMCPDiscoveryCache(ttl_seconds=90.0, max_size=16)
    ws = uuid.uuid4()
    empty_key = _make_key(workspace_id=ws, server_name="empty")
    broken_key = _make_key(workspace_id=ws, server_name="broken")
    empty_cfg = _server_config(name="empty")
    broken_cfg = _server_config(name="broken")

    calls: dict[str, int] = {"empty": 0, "broken": 0}

    async def fake_discover(
        self: UserMCPClient, server_name: str, config: MCPHttpServerConfig
    ) -> dict[str, MCPToolDefinition]:
        del self, config
        calls[server_name] += 1
        if server_name == "broken" and calls[server_name] == 1:
            req = httpx.Request("POST", "https://mcp.example.test/v1")
            raise httpx.HTTPStatusError(
                "401", request=req, response=httpx.Response(401, request=req)
            )
        return {} if server_name == "empty" else _tool_defs("broken", "back")

    monkeypatch.setattr(UserMCPClient, "_discover_server_tools_once", fake_discover)

    # Real empty listing IS cached on hit 2.
    c1 = UserMCPClient(
        [empty_cfg], discovery_cache=cache, cache_keys={"empty": empty_key}
    )
    assert (await c1.discover_tools_detailed(fail_on_error=False)).definitions == {}
    assert (await c1.discover_tools_detailed(fail_on_error=False)).definitions == {}
    assert calls["empty"] == 1
    assert cache.get(empty_key) == {}

    # Failed tolerant discovery returns {} to caller but is NOT cached.
    c2 = UserMCPClient(
        [broken_cfg], discovery_cache=cache, cache_keys={"broken": broken_key}
    )
    first = await c2.discover_tools_detailed(fail_on_error=False)
    assert first.definitions == {}
    assert "broken" in first.failed_servers
    assert cache.get(broken_key) is None

    second = await c2.discover_tools_detailed(fail_on_error=False)
    assert calls["broken"] == 2
    assert set(second.definitions) == {"mcp__broken__back"}


@pytest.mark.anyio
async def test_discover_user_mcp_tools_explicit_cache_keys_and_budget_exceeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    USER_MCP_DISCOVERY_CACHE.clear()
    ws = uuid.uuid4()
    iid = uuid.uuid4()
    t1 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    cfg = _server_config(name="jira", headers={"Authorization": "Bearer tok"})
    key_v1 = build_user_mcp_discovery_cache_key(
        workspace_id=ws, integration_id=iid, updated_at=t1, config=cfg
    )
    key_v2 = build_user_mcp_discovery_cache_key(
        workspace_id=ws,
        integration_id=iid,
        updated_at=t1 + timedelta(seconds=10),
        config=cfg,
    )

    calls = 0

    async def fake_discover(
        self: UserMCPClient, server_name: str, config: MCPHttpServerConfig
    ) -> dict[str, MCPToolDefinition]:
        nonlocal calls
        del self, config
        calls += 1
        return _tool_defs(server_name, f"t{calls}")

    monkeypatch.setattr(UserMCPClient, "_discover_server_tools_once", fake_discover)

    # Concurrent callers coalesce into 1 RPC, warm hit uses 0 RPCs, updated_at bumps miss.
    results = await asyncio.gather(
        *(
            discover_user_mcp_tools(
                [cfg], fail_on_error=True, cache_keys={"jira": key_v1}
            )
            for _ in range(4)
        )
    )
    assert calls == 1
    assert all(set(r) == {"mcp__jira__t1"} for r in results)

    warm = await discover_user_mcp_tools(
        [cfg], fail_on_error=True, cache_keys={"jira": key_v1}
    )
    assert calls == 1
    assert set(warm) == {"mcp__jira__t1"}

    bumped = await discover_user_mcp_tools(
        [cfg], fail_on_error=True, cache_keys={"jira": key_v2}
    )
    assert calls == 2
    assert set(bumped) == {"mcp__jira__t2"}

    # Auth errors are never cached, and caller cache_keys dict mutations are isolated.
    auth_key = _make_key(workspace_id=ws, server_name="auth")
    auth_cfg = _server_config(name="auth")
    caller_keys = {"auth": auth_key}
    client = UserMCPClient(
        [auth_cfg], discovery_cache=USER_MCP_DISCOVERY_CACHE, cache_keys=caller_keys
    )
    caller_keys.clear()
    assert set(client._cache_keys) == {"auth"}

    async def fail_401(
        self: UserMCPClient, server_name: str, config: MCPHttpServerConfig
    ) -> dict[str, MCPToolDefinition]:
        del self, server_name, config
        req = httpx.Request("POST", "https://mcp.example.test/v1")
        raise httpx.HTTPStatusError(
            "401", request=req, response=httpx.Response(401, request=req)
        )

    monkeypatch.setattr(UserMCPClient, "_discover_server_tools_once", fail_401)
    with pytest.raises(UserMCPDiscoveryAuthError):
        await client.discover_tools(fail_on_error=True)
    assert USER_MCP_DISCOVERY_CACHE.get(auth_key) is None

    # Expired wait_timeout while waiting on a peer raises UserMCPDiscoveryBudgetExceededError.
    monkeypatch.setattr(
        user_client, "MCP_DISCOVERY_TIMEOUT_SECONDS", 0.03, raising=False
    )
    peer_key = _make_key(workspace_id=ws, server_name="queued")
    peer_cfg = _server_config(name="queued")
    peer_started = asyncio.Event()
    peer_release = asyncio.Event()

    async def slow_peer() -> dict[str, MCPToolDefinition]:
        peer_started.set()
        await peer_release.wait()
        return _tool_defs("queued", "ok")

    peer_task = asyncio.create_task(
        USER_MCP_DISCOVERY_CACHE.get_or_discover(peer_key, slow_peer)
    )
    await asyncio.wait_for(peer_started.wait(), timeout=1.0)
    try:
        with pytest.raises(UserMCPDiscoveryBudgetExceededError):
            await discover_user_mcp_tools(
                [peer_cfg], fail_on_error=True, cache_keys={"queued": peer_key}
            )
    finally:
        peer_release.set()
        await peer_task
    USER_MCP_DISCOVERY_CACHE.clear()
