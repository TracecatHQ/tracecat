"""Single-flight TTL cache for raw HTTP user-MCP tool discovery.

Caches only raw ``MCPToolDefinition`` objects (never credentials, headers,
tunnel proxies, or stored tool policies). Callers must apply workspace DB
policy (enabled/status/requires_approval) and explicit tool subsets fresh on
every hit.

Cross-process freshness rests on Postgres ``updated_at`` (advanced on verify
and update), the HMAC ``headers_digest``, and the 90 s TTL; deleted
integrations fail the workspace DB read before any cache lookup.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

import meteorjson as orjson

from tracecat.agent.common.types import MCPHttpServerConfig, MCPToolDefinition

USER_MCP_DISCOVERY_CACHE_TTL_SECONDS = 90.0
USER_MCP_DISCOVERY_CACHE_MAX_SIZE = 512
USER_MCP_DISCOVERY_CACHE_MAX_ENTRY_BYTES = 256 * 1024

# Process-local HMAC key so cache keys bind to resolved credentials without
# storing plaintext secrets or allowing offline dictionary guesses against keys.
_HEADERS_HMAC_KEY = os.urandom(32)


@dataclass(frozen=True, slots=True)
class UserMCPDiscoveryCacheKey:
    """Key covering every input that can change raw HTTP MCP tool discovery."""

    workspace_id: uuid.UUID | None
    integration_id: uuid.UUID
    updated_at: datetime | None
    tunnel_id: str | None
    server_name: str
    url: str
    transport: str
    headers_digest: bytes


@dataclass(frozen=True, slots=True)
class _DiscoveryCacheEntry:
    expires_at: float
    definitions: dict[str, MCPToolDefinition]


class SharedDiscoveryError(RuntimeError):
    """Per-waiter wrapper around a shared in-flight discovery failure.

    Each concurrent waiter receives its own wrapper instance with ``__cause__``
    set to the shared leader exception so waiters do not alias one wrapper's
    traceback or context.
    """


@dataclass(slots=True)
class _InflightDiscovery:
    done: asyncio.Event
    definitions: dict[str, MCPToolDefinition] | None = None
    error: Exception | None = None


def compute_headers_digest(headers: Mapping[str, str] | None) -> bytes:
    """Return a keyed HMAC-SHA256 digest of normalized HTTP headers.

    Header names are lowercased with last-write-wins semantics to match
    ``_create_transport`` header normalization, and fields are length-prefixed
    to prevent delimiter collisions.
    """
    normalized = {name.lower(): value for name, value in (headers or {}).items()}
    mac = hmac.new(_HEADERS_HMAC_KEY, digestmod=hashlib.sha256)
    for name, value in sorted(normalized.items()):
        name_bytes = name.encode("utf-8")
        value_bytes = value.encode("utf-8")
        mac.update(f"{len(name_bytes)}:".encode("ascii"))
        mac.update(name_bytes)
        mac.update(f":{len(value_bytes)}:".encode("ascii"))
        mac.update(value_bytes)
        mac.update(b";")
    return mac.digest()


def build_user_mcp_discovery_cache_key(
    *,
    workspace_id: uuid.UUID | None,
    integration_id: uuid.UUID,
    updated_at: datetime | None,
    config: MCPHttpServerConfig,
) -> UserMCPDiscoveryCacheKey:
    """Build a cache key for an integration-backed HTTP MCP server."""
    return UserMCPDiscoveryCacheKey(
        workspace_id=workspace_id,
        integration_id=integration_id,
        updated_at=updated_at,
        tunnel_id=config.get("tunnel_id"),
        server_name=config["name"],
        url=config["url"],
        transport=config.get("transport", "http"),
        headers_digest=compute_headers_digest(config.get("headers")),
    )


def clone_tool_definitions(
    definitions: Mapping[str, MCPToolDefinition],
) -> dict[str, MCPToolDefinition]:
    """Return an isolated copy so downstream callers cannot mutate cached schemas."""
    return {
        name: MCPToolDefinition(
            name=tool_def.name,
            description=tool_def.description,
            parameters_json_schema=copy.deepcopy(tool_def.parameters_json_schema),
        )
        for name, tool_def in definitions.items()
    }


class UserMCPDiscoveryCache:
    """Bounded LRU+TTL single-flight cache for raw HTTP MCP tool discovery."""

    def __init__(
        self,
        *,
        ttl_seconds: float = USER_MCP_DISCOVERY_CACHE_TTL_SECONDS,
        max_size: int = USER_MCP_DISCOVERY_CACHE_MAX_SIZE,
        max_entry_bytes: int = USER_MCP_DISCOVERY_CACHE_MAX_ENTRY_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_size <= 0:
            raise ValueError("max_size must be positive")
        if max_entry_bytes <= 0:
            raise ValueError("max_entry_bytes must be positive")
        self._ttl_seconds = ttl_seconds
        self._max_size = max_size
        self._max_entry_bytes = max_entry_bytes
        self._clock = clock
        self._entries: OrderedDict[UserMCPDiscoveryCacheKey, _DiscoveryCacheEntry] = (
            OrderedDict()
        )
        self._inflight: dict[UserMCPDiscoveryCacheKey, _InflightDiscovery] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: UserMCPDiscoveryCacheKey) -> dict[str, MCPToolDefinition] | None:
        """Return freshly cloned tool definitions if present and unexpired."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return clone_tool_definitions(entry.definitions)

    async def _await_inflight(
        self, inflight: _InflightDiscovery
    ) -> dict[str, MCPToolDefinition] | None:
        """Wait for an active peer discovery; returns cloned tools or None to retry."""
        await inflight.done.wait()
        if inflight.definitions is not None:
            return clone_tool_definitions(inflight.definitions)
        if inflight.error is not None:
            raise SharedDiscoveryError(
                type(inflight.error).__name__
            ) from inflight.error
        return None

    async def get_or_discover(
        self,
        key: UserMCPDiscoveryCacheKey,
        fetch: Callable[[], Awaitable[dict[str, MCPToolDefinition]]],
        *,
        slots: asyncio.Semaphore | None = None,
        share_error: Callable[[Exception], bool] | None = None,
    ) -> dict[str, MCPToolDefinition]:
        """Return cached definitions or coalesce concurrent misses per key.

        When ``slots`` is provided, a concurrency slot is acquired *before*
        claiming in-flight ownership so a queued task never blocks an idle peer,
        and is released *before* awaiting any peer that registered first so
        waiters never hold local slots. Upstream errors raised by ``fetch`` are
        broadcast to current waiters (when allowed by ``share_error``) without
        being retained in the TTL cache.
        """
        while True:
            if (cached := self.get(key)) is not None:
                return cached

            if (inflight := self._inflight.get(key)) is not None:
                if (shared := await self._await_inflight(inflight)) is not None:
                    return shared
                continue

            if slots is not None:
                await slots.acquire()

            slot_held = slots is not None
            peer_inflight: _InflightDiscovery | None = None
            try:
                if (cached := self.get(key)) is not None:
                    return cached

                if (existing := self._inflight.get(key)) is not None:
                    peer_inflight = existing
                else:
                    inflight = _InflightDiscovery(done=asyncio.Event())
                    self._inflight[key] = inflight
                    try:
                        snapshot = clone_tool_definitions(await fetch())
                        self._store(key, snapshot)
                        inflight.definitions = snapshot
                        return clone_tool_definitions(snapshot)
                    except Exception as exc:
                        if share_error is None or share_error(exc):
                            inflight.error = exc
                        raise
                    finally:
                        if self._inflight.get(key) is inflight:
                            del self._inflight[key]
                        inflight.done.set()
            finally:
                if slot_held and slots is not None:
                    slots.release()

            if peer_inflight is not None:
                if (shared := await self._await_inflight(peer_inflight)) is not None:
                    return shared

    def _store(
        self,
        key: UserMCPDiscoveryCacheKey,
        definitions: dict[str, MCPToolDefinition],
    ) -> None:
        try:
            serialized_size = len(
                orjson.dumps([tool_def.to_dict() for tool_def in definitions.values()])
            )
        except TypeError:
            return
        if serialized_size > self._max_entry_bytes:
            return

        now = self._clock()
        expired_keys = [
            existing_key
            for existing_key, entry in self._entries.items()
            if entry.expires_at <= now
        ]
        for expired_key in expired_keys:
            self._entries.pop(expired_key, None)

        self._entries[key] = _DiscoveryCacheEntry(
            expires_at=now + self._ttl_seconds,
            definitions=definitions,
        )
        self._entries.move_to_end(key)

        while len(self._entries) > self._max_size:
            self._entries.popitem(last=False)

    def clear(self) -> None:
        """Remove all cached entries (for test isolation)."""
        self._entries.clear()


USER_MCP_DISCOVERY_CACHE = UserMCPDiscoveryCache()
