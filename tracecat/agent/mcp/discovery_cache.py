"""Single-flight TTL cache for raw HTTP user-MCP tool discovery.

Caches only raw ``MCPToolDefinition`` objects (never credentials, headers,
tunnel proxies, or stored tool policies). Callers must apply workspace DB
policy (enabled/status/requires_approval) and explicit tool subsets fresh on
every hit.

Kept free of ``fastmcp`` imports so API services such as ``IntegrationService``
can invalidate entries at module scope without triggering beartype import hooks
inside Temporal workflow sandboxes.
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
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from tracecat.agent.common.types import MCPHttpServerConfig, MCPToolDefinition

USER_MCP_DISCOVERY_CACHE_TTL_SECONDS = 90.0
USER_MCP_DISCOVERY_CACHE_MAX_SIZE = 512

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


@dataclass(slots=True)
class _KeyLock:
    lock: asyncio.Lock
    waiters: int = 0
    generation: int = 0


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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_size <= 0:
            raise ValueError("max_size must be positive")
        self._ttl_seconds = ttl_seconds
        self._max_size = max_size
        self._clock = clock
        self._entries: OrderedDict[UserMCPDiscoveryCacheKey, _DiscoveryCacheEntry] = (
            OrderedDict()
        )
        self._locks: dict[UserMCPDiscoveryCacheKey, _KeyLock] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def contains_fresh(self, key: UserMCPDiscoveryCacheKey) -> bool:
        """Return whether an unexpired entry exists without cloning definitions."""
        entry = self._entries.get(key)
        if entry is None:
            return False
        if entry.expires_at <= self._clock():
            self._entries.pop(key, None)
            return False
        return True

    def get(self, key: UserMCPDiscoveryCacheKey) -> dict[str, MCPToolDefinition] | None:
        """Return cloned cached tool definitions if present and unexpired."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return clone_tool_definitions(entry.definitions)

    async def get_or_discover(
        self,
        key: UserMCPDiscoveryCacheKey,
        fetch: Callable[[], Awaitable[dict[str, MCPToolDefinition]]],
    ) -> dict[str, MCPToolDefinition]:
        """Return cached definitions or coalesce concurrent misses per key.

        Errors raised by ``fetch`` are never cached. If ``invalidate`` runs
        while ``fetch`` is in flight, the stale result is returned to the
        in-flight caller without repopulating the cache.
        """
        if (cached := self.get(key)) is not None:
            return cached

        key_lock = self._locks.get(key)
        if key_lock is None:
            key_lock = _KeyLock(lock=asyncio.Lock())
            self._locks[key] = key_lock
        key_lock.waiters += 1
        try:
            async with key_lock.lock:
                if (cached := self.get(key)) is not None:
                    return cached
                start_generation = key_lock.generation
                definitions = await fetch()
                if key_lock.generation == start_generation:
                    self._store(key, definitions)
                return clone_tool_definitions(definitions)
        finally:
            key_lock.waiters -= 1
            if key_lock.waiters == 0 and self._locks.get(key) is key_lock:
                del self._locks[key]

    def _store(
        self,
        key: UserMCPDiscoveryCacheKey,
        definitions: Mapping[str, MCPToolDefinition],
    ) -> None:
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
            definitions=clone_tool_definitions(definitions),
        )
        self._entries.move_to_end(key)

        while len(self._entries) > self._max_size:
            self._entries.popitem(last=False)

    def invalidate(
        self,
        *,
        workspace_id: uuid.UUID | None = None,
        integration_id: uuid.UUID | None = None,
    ) -> int:
        """Evict matching cache entries and mark matching in-flight fetches stale."""

        def _matches(key: UserMCPDiscoveryCacheKey) -> bool:
            if workspace_id is not None and key.workspace_id != workspace_id:
                return False
            if integration_id is not None and key.integration_id != integration_id:
                return False
            return True

        matching_keys = [key for key in self._entries if _matches(key)]
        for key in matching_keys:
            self._entries.pop(key, None)

        for key, key_lock in self._locks.items():
            if _matches(key):
                key_lock.generation += 1

        return len(matching_keys)

    def clear(self) -> None:
        """Remove all entries and mark all in-flight fetches stale."""
        self.invalidate()


USER_MCP_DISCOVERY_CACHE = UserMCPDiscoveryCache()

_discovery_cache_keys_var: ContextVar[Mapping[str, UserMCPDiscoveryCacheKey] | None] = (
    ContextVar("user_mcp_discovery_cache_keys", default=None)
)


def invalidate_user_mcp_discovery_cache(
    *,
    workspace_id: uuid.UUID | None = None,
    integration_id: uuid.UUID | None = None,
) -> int:
    """Invalidate process-local HTTP MCP discovery cache entries."""
    return USER_MCP_DISCOVERY_CACHE.invalidate(
        workspace_id=workspace_id,
        integration_id=integration_id,
    )


@contextmanager
def user_mcp_discovery_cache_context(
    cache_keys: Mapping[str, UserMCPDiscoveryCacheKey] | None,
) -> Iterator[None]:
    """Attach per-server cache keys for ``discover_user_mcp_tools`` calls."""
    token = _discovery_cache_keys_var.set(cache_keys or None)
    try:
        yield
    finally:
        _discovery_cache_keys_var.reset(token)


def current_user_mcp_discovery_cache_keys() -> (
    Mapping[str, UserMCPDiscoveryCacheKey] | None
):
    """Return active per-server discovery cache keys for the current task."""
    return _discovery_cache_keys_var.get()
