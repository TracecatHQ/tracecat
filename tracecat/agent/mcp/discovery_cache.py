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

import orjson

from tracecat.agent.common.types import MCPHttpServerConfig, MCPToolDefinition

USER_MCP_DISCOVERY_CACHE_TTL_SECONDS = 90.0
USER_MCP_DISCOVERY_CACHE_MAX_SIZE = 512
USER_MCP_DISCOVERY_CACHE_MAX_BYTES = 32 * 1024 * 1024
USER_MCP_DISCOVERY_CACHE_MAX_ENTRY_BYTES = 2 * 1024 * 1024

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
    payload: bytes


class SharedDiscoveryError(RuntimeError):
    """Per-waiter wrapper around a shared in-flight discovery failure.

    Each concurrent waiter gets its own exception instance chained to the
    leader's failure via ``__cause__`` so waiters never alias or mutate one
    exception object's traceback or cause chain.
    """


@dataclass(slots=True)
class _InflightDiscovery:
    done: asyncio.Event
    waiters: int = 0
    generation: int = 0
    payload: bytes | None = None
    definitions: dict[str, MCPToolDefinition] | None = None
    error: Exception | None = None
    succeeded: bool = False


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


def _serialize_definitions(
    definitions: Mapping[str, MCPToolDefinition],
) -> bytes | None:
    """Serialize tool definitions to compact JSON bytes for exact RAM budgeting."""
    try:
        return orjson.dumps([tool_def.to_dict() for tool_def in definitions.values()])
    except TypeError:
        return None


def _deserialize_definitions(payload: bytes) -> dict[str, MCPToolDefinition]:
    """Reconstruct isolated ``MCPToolDefinition`` objects from cached JSON bytes."""
    raw_items: list[dict[str, object]] = orjson.loads(payload)
    return {
        item_def.name: item_def
        for raw in raw_items
        if (item_def := MCPToolDefinition.from_dict(raw))
    }


class UserMCPDiscoveryCache:
    """Bounded LRU+TTL single-flight cache for raw HTTP MCP tool discovery."""

    def __init__(
        self,
        *,
        ttl_seconds: float = USER_MCP_DISCOVERY_CACHE_TTL_SECONDS,
        max_size: int = USER_MCP_DISCOVERY_CACHE_MAX_SIZE,
        max_bytes: int = USER_MCP_DISCOVERY_CACHE_MAX_BYTES,
        max_entry_bytes: int = USER_MCP_DISCOVERY_CACHE_MAX_ENTRY_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_size <= 0:
            raise ValueError("max_size must be positive")
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if max_entry_bytes <= 0:
            raise ValueError("max_entry_bytes must be positive")
        self._ttl_seconds = ttl_seconds
        self._max_size = max_size
        self._max_bytes = max_bytes
        self._max_entry_bytes = max_entry_bytes
        self._clock = clock
        self._entries: OrderedDict[UserMCPDiscoveryCacheKey, _DiscoveryCacheEntry] = (
            OrderedDict()
        )
        self._total_bytes = 0
        self._inflight: dict[UserMCPDiscoveryCacheKey, _InflightDiscovery] = {}

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def total_bytes(self) -> int:
        """Total serialized payload bytes currently retained in the cache."""
        return self._total_bytes

    def _pop_entry(self, key: UserMCPDiscoveryCacheKey) -> bool:
        entry = self._entries.pop(key, None)
        if entry is None:
            return False
        self._total_bytes -= len(entry.payload)
        return True

    def get(self, key: UserMCPDiscoveryCacheKey) -> dict[str, MCPToolDefinition] | None:
        """Return freshly deserialized tool definitions if present and unexpired."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._pop_entry(key)
            return None
        self._entries.move_to_end(key)
        return _deserialize_definitions(entry.payload)

    async def _await_inflight(
        self, inflight: _InflightDiscovery
    ) -> tuple[bool, dict[str, MCPToolDefinition] | None]:
        """Wait for an active peer discovery; returns ``(handled, definitions)``."""
        inflight.waiters += 1
        try:
            await inflight.done.wait()
        finally:
            inflight.waiters -= 1
        if inflight.succeeded:
            if inflight.payload is not None:
                return (True, _deserialize_definitions(inflight.payload))
            if inflight.definitions is not None:
                return (True, clone_tool_definitions(inflight.definitions))
        if inflight.error is not None:
            raise SharedDiscoveryError(
                type(inflight.error).__name__
            ) from inflight.error
        return (False, None)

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
        registering global in-flight ownership so a queued task never blocks an
        idle peer, and is released *before* awaiting any peer that registered
        first so waiters never hold local slots.

        In-flight results are shared across concurrent waiters even when an
        oversized payload is skipped from TTL retention, preventing concurrent
        callers from serializing into repeated discoveries. Upstream errors
        raised by ``fetch`` are broadcast to current waiters (when allowed by
        ``share_error``) without ever being retained in the TTL cache, so
        subsequent callers retry fresh. If ``invalidate`` runs while ``fetch``
        is in flight, the stale result is neither cached nor shared with waiters.
        """
        while True:
            if (cached := self.get(key)) is not None:
                return cached

            if (inflight := self._inflight.get(key)) is not None:
                handled, shared = await self._await_inflight(inflight)
                if handled and shared is not None:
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
                    # A peer elected itself leader while we waited for a slot;
                    # release our slot immediately before awaiting the peer.
                    peer_inflight = existing
                else:
                    inflight = _InflightDiscovery(done=asyncio.Event())
                    self._inflight[key] = inflight
                    start_generation = inflight.generation
                    try:
                        definitions = await fetch()
                        payload = _serialize_definitions(definitions)
                        if inflight.generation == start_generation:
                            if payload is not None:
                                self._store_payload(key, payload)
                                inflight.payload = payload
                            else:
                                inflight.definitions = definitions
                            inflight.succeeded = True
                        if payload is not None:
                            return _deserialize_definitions(payload)
                        return clone_tool_definitions(definitions)
                    except Exception as exc:
                        if inflight.generation == start_generation and (
                            share_error is None or share_error(exc)
                        ):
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
                handled, shared = await self._await_inflight(peer_inflight)
                if handled and shared is not None:
                    return shared
                continue

    def _store_payload(
        self,
        key: UserMCPDiscoveryCacheKey,
        payload: bytes,
    ) -> None:
        now = self._clock()
        expired_keys = [
            existing_key
            for existing_key, entry in self._entries.items()
            if entry.expires_at <= now
        ]
        for expired_key in expired_keys:
            self._pop_entry(expired_key)

        self._pop_entry(key)

        size_bytes = len(payload)
        if size_bytes > self._max_entry_bytes or size_bytes > self._max_bytes:
            return

        self._entries[key] = _DiscoveryCacheEntry(
            expires_at=now + self._ttl_seconds,
            payload=payload,
        )
        self._total_bytes += size_bytes
        self._entries.move_to_end(key)

        while (
            len(self._entries) > self._max_size or self._total_bytes > self._max_bytes
        ):
            oldest_key = next(iter(self._entries))
            self._pop_entry(oldest_key)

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
            self._pop_entry(key)

        for key, inflight in self._inflight.items():
            if _matches(key):
                inflight.generation += 1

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
