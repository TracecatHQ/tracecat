"""Tests for the single-flight TTL cache for raw HTTP user-MCP discovery."""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.common.exceptions import (
    UserMCPDiscoveryAuthError,
    UserMCPDiscoveryBudgetExceededError,
)
from tracecat.agent.common.types import MCPHttpServerConfig, MCPToolDefinition
from tracecat.agent.mcp import user_client
from tracecat.agent.mcp.discovery_cache import (
    USER_MCP_DISCOVERY_CACHE,
    UserMCPDiscoveryCache,
    UserMCPDiscoveryCacheKey,
    build_user_mcp_discovery_cache_key,
    compute_headers_digest,
    invalidate_user_mcp_discovery_cache,
    user_mcp_discovery_cache_context,
)
from tracecat.agent.mcp.user_client import UserMCPClient, discover_user_mcp_tools
from tracecat.auth.types import Role
from tracecat.db.models import MCPIntegration
from tracecat.integrations.schemas import MCPToolSummary
from tracecat.integrations.service import IntegrationService


def _server_config(
    *,
    name: str = "jira",
    url: str = "https://mcp.example.test/mcp",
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


def _tool_defs(server: str, *names: str) -> dict[str, MCPToolDefinition]:
    return {
        f"mcp__{server}__{name}": MCPToolDefinition(
            name=f"mcp__{server}__{name}",
            description=f"{name} description",
            parameters_json_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
        )
        for name in names
    }


def _make_key(
    *,
    workspace_id: uuid.UUID | None = None,
    integration_id: uuid.UUID | None = None,
    updated_at: datetime | None = None,
    tunnel_id: str | None = None,
    server_name: str = "jira",
    url: str = "https://mcp.example.test/mcp",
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


@pytest.mark.anyio
async def test_single_flight_coalesces_concurrent_callers() -> None:
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    key = _make_key(workspace_id=uuid.uuid4())
    started = asyncio.Event()
    release = asyncio.Event()
    fetch_calls = 0

    async def fetch() -> dict[str, MCPToolDefinition]:
        nonlocal fetch_calls
        fetch_calls += 1
        started.set()
        await release.wait()
        return _tool_defs("jira", "search")

    tasks = [asyncio.create_task(cache.get_or_discover(key, fetch)) for _ in range(20)]
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks)

    assert fetch_calls == 1
    assert all(set(result) == {"mcp__jira__search"} for result in results)
    # In-flight state is cleaned up once the leader exits.
    assert cache._inflight == {}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mutated_field",
    [
        "workspace_id",
        "integration_id",
        "updated_at",
        "tunnel_id",
        "server_name",
        "url",
        "transport",
        "headers",
    ],
)
async def test_each_key_input_change_causes_cache_miss(mutated_field: str) -> None:
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    base_time = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    base_kwargs: dict[str, Any] = {
        "workspace_id": uuid.uuid4(),
        "integration_id": uuid.uuid4(),
        "updated_at": base_time,
        "tunnel_id": str(uuid.uuid4()),
        "server_name": "jira",
        "url": "https://mcp.example.test/mcp",
        "transport": "http",
        "headers": {"Authorization": "Bearer token-a"},
    }
    mutations: dict[str, Any] = {
        "workspace_id": uuid.uuid4(),
        "integration_id": uuid.uuid4(),
        "updated_at": base_time + timedelta(seconds=1),
        "tunnel_id": str(uuid.uuid4()),
        "server_name": "jira_alt",
        "url": "https://mcp-other.example.test/mcp",
        "transport": "sse",
        "headers": {"Authorization": "Bearer token-b"},
    }

    key1 = _make_key(**base_kwargs)
    key2 = _make_key(**{**base_kwargs, mutated_field: mutations[mutated_field]})
    assert key1 != key2

    calls = 0

    async def fetch() -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        return _tool_defs("jira", f"tool_{calls}")

    first = await cache.get_or_discover(key1, fetch)
    second = await cache.get_or_discover(key2, fetch)

    assert calls == 2
    assert first != second


def test_headers_digest_normalizes_case_and_order_and_never_stores_secrets() -> None:
    secret_value = "Bearer synthetic-never-store-plaintext-secret"
    digest_a = compute_headers_digest({"Authorization": secret_value, "X-Tenant": "t1"})
    digest_b = compute_headers_digest({"x-tenant": "t1", "authorization": secret_value})
    digest_c = compute_headers_digest({"Authorization": "Bearer different"})

    assert digest_a == digest_b
    assert digest_a != digest_c

    key = _make_key(
        workspace_id=uuid.uuid4(),
        headers={"Authorization": secret_value},
    )
    assert secret_value not in repr(key)
    assert secret_value.encode() not in key.headers_digest


@pytest.mark.anyio
async def test_cached_definitions_are_isolated_from_caller_mutation() -> None:
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    key = _make_key(workspace_id=uuid.uuid4())
    secret_token = "Bearer synthetic-secret-must-not-leak"

    await cache.get_or_discover(
        key,
        AsyncMock(return_value=_tool_defs("jira", "search")),
    )
    # Inspect cached entry: only raw MCPToolDefinition objects, no credentials.
    stored_entry = cache._entries[key]
    assert secret_token not in repr(stored_entry)

    first = cache.get(key)
    assert first is not None
    first["mcp__jira__search"].parameters_json_schema["properties"]["mutated"] = True
    first.pop("mcp__jira__search")

    second = cache.get(key)
    assert second is not None
    assert "mcp__jira__search" in second
    assert (
        "mutated"
        not in second["mcp__jira__search"].parameters_json_schema["properties"]
    )


@pytest.mark.anyio
async def test_ttl_expiration_and_lru_max_size_bounds() -> None:
    now = 100.0
    cache = UserMCPDiscoveryCache(ttl_seconds=90.0, max_size=2, clock=lambda: now)
    ws = uuid.uuid4()
    key_a = _make_key(workspace_id=ws, server_name="a")
    key_b = _make_key(workspace_id=ws, server_name="b")
    key_c = _make_key(workspace_id=ws, server_name="c")

    await cache.get_or_discover(key_a, AsyncMock(return_value=_tool_defs("a", "t")))
    await cache.get_or_discover(key_b, AsyncMock(return_value=_tool_defs("b", "t")))
    # Touch key_a so key_b becomes least-recently used.
    assert cache.get(key_a) is not None
    await cache.get_or_discover(key_c, AsyncMock(return_value=_tool_defs("c", "t")))

    assert len(cache) == 2
    assert cache.get(key_b) is None
    assert cache.get(key_a) is not None
    assert cache.get(key_c) is not None

    # Advance past TTL -> entries expire.
    now += 90.0
    assert cache.get(key_a) is None
    assert cache.get(key_c) is None
    assert len(cache) == 0


@pytest.mark.anyio
async def test_errors_are_never_cached_and_leader_cancellation_lets_waiter_run() -> (
    None
):
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    key = _make_key(workspace_id=uuid.uuid4())
    attempts = 0

    async def fail_then_succeed() -> dict[str, MCPToolDefinition]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient upstream failure")
        return _tool_defs("jira", "search")

    with pytest.raises(RuntimeError, match="transient"):
        await cache.get_or_discover(key, fail_then_succeed)
    assert len(cache) == 0

    result = await cache.get_or_discover(key, fail_then_succeed)
    assert attempts == 2
    assert set(result) == {"mcp__jira__search"}

    # Now test leader cancellation while a waiter is queued.
    key2 = _make_key(workspace_id=uuid.uuid4())
    leader_started = asyncio.Event()
    leader_calls = 0

    async def slow_then_fast() -> dict[str, MCPToolDefinition]:
        nonlocal leader_calls
        leader_calls += 1
        if leader_calls == 1:
            leader_started.set()
            await asyncio.Event().wait()
        return _tool_defs("jira", "recovered")

    leader = asyncio.create_task(cache.get_or_discover(key2, slow_then_fast))
    await asyncio.wait_for(leader_started.wait(), timeout=1.0)
    waiter = asyncio.create_task(cache.get_or_discover(key2, slow_then_fast))
    await asyncio.sleep(0)

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    recovered = await asyncio.wait_for(waiter, timeout=1.0)
    assert leader_calls == 2
    assert set(recovered) == {"mcp__jira__recovered"}
    assert cache._inflight == {}


@pytest.mark.anyio
async def test_invalidate_scopes_to_integration_and_guards_inflight_writes() -> None:
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    ws1, ws2 = uuid.uuid4(), uuid.uuid4()
    id1, id2 = uuid.uuid4(), uuid.uuid4()
    key_target = _make_key(workspace_id=ws1, integration_id=id1)
    key_other_integration = _make_key(workspace_id=ws1, integration_id=id2)
    key_other_workspace = _make_key(workspace_id=ws2, integration_id=id1)

    await cache.get_or_discover(
        key_other_integration, AsyncMock(return_value=_tool_defs("jira", "other_id"))
    )
    await cache.get_or_discover(
        key_other_workspace, AsyncMock(return_value=_tool_defs("jira", "other_ws"))
    )

    # Start an in-flight fetch for key_target, then invalidate before it returns.
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fetch_target() -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return _tool_defs("jira", "stale")
        return _tool_defs("jira", "fresh")

    inflight = asyncio.create_task(cache.get_or_discover(key_target, fetch_target))
    await asyncio.wait_for(started.wait(), timeout=1.0)

    cache.invalidate(workspace_id=ws1, integration_id=id1)
    release.set()
    stale_result = await inflight
    assert set(stale_result) == {"mcp__jira__stale"}

    # Stale in-flight result was NOT cached; next caller fetches fresh data.
    assert cache.get(key_target) is None
    fresh_result = await cache.get_or_discover(key_target, fetch_target)
    assert calls == 2
    assert set(fresh_result) == {"mcp__jira__fresh"}

    # Unrelated workspace/integration entries stayed warm.
    assert cache.get(key_other_integration) is not None
    assert cache.get(key_other_workspace) is not None


@pytest.mark.anyio
async def test_user_mcp_client_single_flight_and_warm_cache_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    ws = uuid.uuid4()
    iid = uuid.uuid4()
    cfg = _server_config(name="jira", headers={"Authorization": "Bearer token"})
    key = build_user_mcp_discovery_cache_key(
        workspace_id=ws,
        integration_id=iid,
        updated_at=datetime.now(UTC),
        config=cfg,
    )

    started = asyncio.Event()
    release = asyncio.Event()
    remote_calls = 0

    async def fake_discover_once(
        self: UserMCPClient, server_name: str, config: MCPHttpServerConfig
    ) -> dict[str, MCPToolDefinition]:
        nonlocal remote_calls
        remote_calls += 1
        started.set()
        await release.wait()
        return _tool_defs(server_name, "search")

    monkeypatch.setattr(
        UserMCPClient, "_discover_server_tools_once", fake_discover_once
    )

    clients = [
        UserMCPClient([cfg], discovery_cache=cache, cache_keys={"jira": key})
        for _ in range(10)
    ]
    tasks = [asyncio.create_task(c.discover_tools(fail_on_error=True)) for c in clients]
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks)

    assert remote_calls == 1
    assert all(set(r) == {"mcp__jira__search"} for r in results)

    # Warm follow-up hits cache without touching _discover_server_tools_once.
    warm = await UserMCPClient(
        [cfg], discovery_cache=cache, cache_keys={"jira": key}
    ).discover_tools(fail_on_error=True)
    assert remote_calls == 1
    assert set(warm) == {"mcp__jira__search"}


@pytest.mark.anyio
async def test_user_mcp_client_does_not_cache_auth_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    cfg = _server_config(name="jira")
    key = _make_key(workspace_id=uuid.uuid4())
    calls = 0

    async def fail_auth(
        self: UserMCPClient, server_name: str, config: MCPHttpServerConfig
    ) -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        request = httpx.Request("POST", config["url"])
        response = httpx.Response(401, request=request)
        raise httpx.HTTPStatusError("Unauthorized", request=request, response=response)

    monkeypatch.setattr(UserMCPClient, "_discover_server_tools_once", fail_auth)

    with pytest.raises(UserMCPDiscoveryAuthError):
        await UserMCPClient(
            [cfg], discovery_cache=cache, cache_keys={"jira": key}
        ).discover_tools(fail_on_error=True)

    assert len(cache) == 0
    # Second call retries rather than serving a cached failure.
    with pytest.raises(UserMCPDiscoveryAuthError):
        await UserMCPClient(
            [cfg], discovery_cache=cache, cache_keys={"jira": key}
        ).discover_tools(fail_on_error=True)
    assert calls == 2


@pytest.mark.anyio
async def test_discover_user_mcp_tools_uses_context_cache_and_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    USER_MCP_DISCOVERY_CACHE.clear()
    ws = uuid.uuid4()
    iid = uuid.uuid4()
    cfg = _server_config(name="jira")
    key = build_user_mcp_discovery_cache_key(
        workspace_id=ws,
        integration_id=iid,
        updated_at=datetime.now(UTC),
        config=cfg,
    )
    calls = 0

    async def fake_once(
        self: UserMCPClient, server_name: str, config: MCPHttpServerConfig
    ) -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        return _tool_defs(server_name, f"v{calls}")

    monkeypatch.setattr(UserMCPClient, "_discover_server_tools_once", fake_once)

    with user_mcp_discovery_cache_context({"jira": key}):
        first = await discover_user_mcp_tools([cfg], fail_on_error=True)
        second = await discover_user_mcp_tools([cfg], fail_on_error=True)

    assert calls == 1
    assert set(first) == {"mcp__jira__v1"}
    assert set(second) == {"mcp__jira__v1"}

    assert invalidate_user_mcp_discovery_cache(workspace_id=ws, integration_id=iid) == 1

    with user_mcp_discovery_cache_context({"jira": key}):
        third = await discover_user_mcp_tools([cfg], fail_on_error=True)

    assert calls == 2
    assert set(third) == {"mcp__jira__v2"}
    USER_MCP_DISCOVERY_CACHE.clear()


@pytest.mark.anyio
async def test_persist_mcp_integration_tools_invalidates_discovery_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    USER_MCP_DISCOVERY_CACHE.clear()
    ws_id = uuid.uuid4()
    org_id = uuid.uuid4()
    integration_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=ws_id,
        organization_id=org_id,
    )
    key = _make_key(workspace_id=ws_id, integration_id=integration_id)
    await USER_MCP_DISCOVERY_CACHE.get_or_discover(
        key, AsyncMock(return_value=_tool_defs("jira", "search"))
    )
    assert USER_MCP_DISCOVERY_CACHE.get(key) is not None

    session = MagicMock(spec=AsyncSession)
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    service = IntegrationService(session, role=role)
    integration = MagicMock(
        spec=MCPIntegration,
        id=integration_id,
        workspace_id=ws_id,
        tools=[{"name": "search", "description": "Search"}],
    )
    monkeypatch.setattr(
        service, "get_mcp_integration", AsyncMock(return_value=integration)
    )
    flag_calls: list[tuple[Any, str]] = []
    monkeypatch.setattr(
        "tracecat.integrations.service.flag_modified",
        lambda obj, attr: flag_calls.append((obj, attr)),
    )

    await service.persist_mcp_integration_tools(
        mcp_integration_id=integration_id,
        discovered_tools=[MCPToolSummary(name="search", description="Search")],
    )

    assert flag_calls == [(integration, "tools")]
    assert USER_MCP_DISCOVERY_CACHE.get(key) is None


@pytest.mark.anyio
async def test_byte_budget_evicts_lru_and_skips_oversized_entries() -> None:
    cache = UserMCPDiscoveryCache(
        ttl_seconds=60.0,
        max_size=512,
        max_bytes=5_000,
        max_entry_bytes=2_000,
    )
    ws = uuid.uuid4()

    def _sized_tools(server: str, payload_len: int) -> dict[str, MCPToolDefinition]:
        return {
            f"mcp__{server}__big": MCPToolDefinition(
                name=f"mcp__{server}__big",
                description="x" * payload_len,
                parameters_json_schema={"type": "object"},
            )
        }

    # Entry exceeding max_entry_bytes is returned to caller but never retained.
    oversized_key = _make_key(workspace_id=ws, server_name="oversized")
    oversized = await cache.get_or_discover(
        oversized_key, AsyncMock(return_value=_sized_tools("oversized", 2_500))
    )
    assert "mcp__oversized__big" in oversized
    assert len(cache) == 0
    assert cache.total_bytes == 0

    # Sequential ~1.5 KiB entries evict oldest once total_bytes > 5_000.
    keys = [_make_key(workspace_id=ws, server_name=f"s{i}") for i in range(6)]
    for i, key in enumerate(keys):
        await cache.get_or_discover(
            key, AsyncMock(return_value=_sized_tools(f"s{i}", 1_500))
        )
        assert cache.total_bytes <= 5_000

    assert len(cache) <= 3
    assert cache.get(keys[0]) is None
    assert cache.get(keys[-1]) is not None

    cache.clear()
    assert len(cache) == 0
    assert cache.total_bytes == 0


@pytest.mark.anyio
async def test_oversized_discovery_coalesces_concurrent_callers_without_retaining() -> (
    None
):
    """Concurrent callers share an oversized in-flight discovery without serializing."""
    cache = UserMCPDiscoveryCache(
        ttl_seconds=60.0,
        max_size=16,
        max_bytes=5_000,
        max_entry_bytes=2_000,
    )
    key = _make_key(workspace_id=uuid.uuid4(), server_name="oversized")
    fetch_calls = 0

    async def slow_oversized_fetch() -> dict[str, MCPToolDefinition]:
        nonlocal fetch_calls
        fetch_calls += 1
        await asyncio.sleep(0.05)
        return {
            "mcp__oversized__big": MCPToolDefinition(
                name="mcp__oversized__big",
                description="x" * 3_000,
                parameters_json_schema={"type": "object"},
            )
        }

    results = await asyncio.wait_for(
        asyncio.gather(
            *(cache.get_or_discover(key, slow_oversized_fetch) for _ in range(4))
        ),
        timeout=1.0,
    )

    assert fetch_calls == 1
    assert all(set(result) == {"mcp__oversized__big"} for result in results)
    # Returned to all concurrent callers, but never retained in the TTL cache.
    assert len(cache) == 0
    assert cache.total_bytes == 0
    assert cache._inflight == {}


@pytest.mark.anyio
async def test_retained_cache_stores_compact_serialized_bytes() -> None:
    """Cached entries store serialized bytes so nested schemas cannot amplify heap 32x."""
    cache = UserMCPDiscoveryCache(
        ttl_seconds=60.0,
        max_size=16,
        max_bytes=256 * 1024,
        max_entry_bytes=128 * 1024,
    )
    key = _make_key(workspace_id=uuid.uuid4(), server_name="nested")
    nested_schema = {
        "type": "object",
        "properties": {
            f"p{i}": {"type": "array", "default": [[], [], [], []]} for i in range(500)
        },
    }
    raw = {
        "mcp__nested__tool": MCPToolDefinition(
            name="mcp__nested__tool",
            description="Nested schema",
            parameters_json_schema=nested_schema,
        )
    }

    await cache.get_or_discover(key, AsyncMock(return_value=raw))

    entry = cache._entries[key]
    assert isinstance(entry.payload, bytes)
    # Retained object is a flat bytes buffer whose heap size matches total_bytes closely.
    assert sys.getsizeof(entry.payload) < cache.total_bytes + 128

    loaded = cache.get(key)
    assert loaded is not None
    assert loaded["mcp__nested__tool"].parameters_json_schema == nested_schema


@pytest.mark.anyio
async def test_inflight_failure_broadcasts_to_concurrent_waiters_without_caching() -> (
    None
):
    """Concurrent waiters share an upstream failure once, while later callers still retry."""
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    key = _make_key(workspace_id=uuid.uuid4(), server_name="flaky")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fail_first_wave_then_succeed() -> dict[str, MCPToolDefinition]:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            raise RuntimeError("upstream down")
        return _tool_defs("flaky", "recovered")

    tasks = [
        asyncio.create_task(cache.get_or_discover(key, fail_first_wave_then_succeed))
        for _ in range(4)
    ]
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)

    assert calls == 1
    assert all(isinstance(r, RuntimeError) for r in results)
    # Each caller gets a distinct exception instance (never aliasing inflight.error).
    assert len({id(r) for r in results}) == len(results)
    assert len(cache) == 0
    assert cache._inflight == {}

    # Next sequential caller retries fresh and succeeds.
    recovered = await cache.get_or_discover(key, fail_first_wave_then_succeed)
    assert calls == 2
    assert set(recovered) == {"mcp__flaky__recovered"}


@pytest.mark.anyio
async def test_user_mcp_client_copies_cache_keys_and_reports_budget_exceeded_on_wait_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cached path isolates caller cache_keys mutations and raises BudgetExceeded on wait expiry."""
    cache = UserMCPDiscoveryCache(ttl_seconds=60.0, max_size=16)
    workspace_id = uuid.uuid4()
    slow_key = _make_key(workspace_id=workspace_id, server_name="slow")
    queued_key = _make_key(workspace_id=workspace_id, server_name="queued")
    caller_keys = {"slow": slow_key, "queued": queued_key}

    configs: list[MCPHttpServerConfig] = [
        {"type": "http", "name": "slow", "url": "https://slow.example.test/mcp"},
        {"type": "http", "name": "queued", "url": "https://queued.example.test/mcp"},
    ]
    client = UserMCPClient(configs, discovery_cache=cache, cache_keys=caller_keys)
    # Mutating caller's dict after construction must not affect client's copy.
    caller_keys.clear()
    assert set(client._cache_keys) == {"slow", "queued"}

    monkeypatch.setattr(user_client, "MCP_DISCOVERY_CONCURRENCY", 1)
    monkeypatch.setattr(
        user_client, "MCP_SERVER_DISCOVERY_TIMEOUT_SECONDS", 0.5, raising=False
    )
    monkeypatch.setattr(
        user_client, "MCP_DISCOVERY_TIMEOUT_SECONDS", 0.04, raising=False
    )

    async def stall_slow(
        self: UserMCPClient, server_name: str, config: MCPHttpServerConfig
    ) -> dict[str, MCPToolDefinition]:
        del self, server_name, config
        await asyncio.sleep(0.5)
        return {}

    monkeypatch.setattr(UserMCPClient, "_discover_server_tools_once", stall_slow)

    result = await client.discover_tools_detailed(fail_on_error=False)
    assert (
        result.failed_servers["queued"] == UserMCPDiscoveryBudgetExceededError.__name__
    )

    # Strict mode raises UserMCPDiscoveryBudgetExceededError when queued on wait_timeout.
    strict_client = UserMCPClient(
        [configs[1]],
        discovery_cache=cache,
        cache_keys={"queued": queued_key},
    )
    # Occupy queued_key in-flight via a peer so strict_client waits on wait_timeout.
    peer_started = asyncio.Event()
    peer_release = asyncio.Event()

    async def slow_peer() -> dict[str, MCPToolDefinition]:
        peer_started.set()
        await peer_release.wait()
        return _tool_defs("queued", "ok")

    peer_task = asyncio.create_task(cache.get_or_discover(queued_key, slow_peer))
    await asyncio.wait_for(peer_started.wait(), timeout=1.0)
    try:
        with pytest.raises(UserMCPDiscoveryBudgetExceededError):
            await strict_client.discover_tools_detailed(fail_on_error=True)
    finally:
        peer_release.set()
        await peer_task
