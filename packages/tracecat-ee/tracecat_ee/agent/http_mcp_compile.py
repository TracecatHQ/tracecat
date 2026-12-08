"""Compile-scoped deduplication for HTTP user-MCP hydration and discovery."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from tracecat.agent.common.exceptions import (
    UserMCPDiscoveryBudgetExceededError,
    UserMCPDiscoveryTimeoutError,
)
from tracecat.agent.common.types import (
    MCPHttpServerConfig,
    MCPServerConfig,
    MCPToolDefinition,
    is_http_mcp_server,
)
from tracecat.agent.mcp import user_client
from tracecat.agent.mcp.discovery_cache import (
    USER_MCP_DISCOVERY_CACHE,
    UserMCPDiscoveryCacheKey,
    clone_tool_definitions,
    compute_headers_digest,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.auth.types import Role
from tracecat.concurrency import gather_or_cancel
from tracecat.exceptions import TracecatValidationError
from tracecat.integrations import mcp_tunnel
from tracecat.integrations.mcp_validation import (
    MCPConfigurationError,
    MCPSecretResolutionError,
)
from tracecat.logger import logger

if TYPE_CHECKING:
    from tracecat.db.models import MCPIntegration
    from tracecat.integrations.schemas import MCPToolSummary


class _ScopeWithMCPServers(Protocol):
    mcp_servers: list[MCPServerConfig] | None


@dataclass(frozen=True, slots=True)
class LoadedHTTPMCPMetadata:
    """Workspace-scoped HTTP MCP rows, stored policies, and secret-free refs."""

    integrations: dict[uuid.UUID, MCPIntegration]
    tool_policies_by_integration_id: dict[uuid.UUID, dict[str, MCPToolSummary]]
    http_ref_by_integration_id: dict[str, MCPHttpServerConfig]


@dataclass(frozen=True, slots=True)
class LoadedHTTPMCPIntegrations:
    """Workspace-scoped HTTP MCP rows, policies, refs, and freshly resolved secrets."""

    integrations: dict[uuid.UUID, MCPIntegration]
    tool_policies_by_integration_id: dict[uuid.UUID, dict[str, MCPToolSummary]]
    http_ref_by_integration_id: dict[str, MCPHttpServerConfig]
    secrets_by_integration_id: dict[uuid.UUID, dict[str, str] | None]


@dataclass(frozen=True, slots=True)
class _InlineCompileDiscoveryKey:
    server_name: str
    url: str
    transport: str
    timeout: int | None
    headers_digest: bytes


type _CompileDiscoveryKey = UserMCPDiscoveryCacheKey | _InlineCompileDiscoveryKey


@dataclass(frozen=True, slots=True)
class _CompiledServerDiscoveryOutcome:
    definitions: dict[str, MCPToolDefinition] | None = None
    error: Exception | None = None


@dataclass(slots=True)
class _InlineInflightDiscovery:
    done: asyncio.Event
    outcome: _CompiledServerDiscoveryOutcome | None = None


def integration_updated_at(integration: MCPIntegration | None) -> datetime | None:
    """Return ``integration.updated_at`` when it is a concrete ``datetime``."""
    if integration is None:
        return None
    updated_at = integration.updated_at
    return updated_at if isinstance(updated_at, datetime) else None


def _resolve_http_refs_by_integration_id(
    svc: Any,
    integration_ids: Sequence[uuid.UUID],
    integrations: Mapping[uuid.UUID, MCPIntegration],
) -> dict[str, MCPHttpServerConfig]:
    """Resolve HTTP refs, isolating single-row validation errors across scopes."""
    try:
        refs = svc.mcp_integration_refs(
            [str(i) for i in integration_ids],
            integrations,
        )
    except TracecatValidationError:
        if len(integration_ids) <= 1:
            refs = None
        else:
            refs = []
            for integration_id in integration_ids:
                try:
                    refs.extend(
                        svc.mcp_integration_refs([str(integration_id)], integrations)
                    )
                except TracecatValidationError:
                    continue
    return {
        ref_id: ref
        for ref in refs or []
        if is_http_mcp_server(ref) and (ref_id := ref.get("id"))
    }


async def load_http_mcp_integrations(
    integration_ids: Sequence[uuid.UUID],
    *,
    role: Role,
) -> LoadedHTTPMCPIntegrations:
    """Load HTTP MCP rows, policies, refs, and secrets in one workspace-scoped read."""
    if not integration_ids:
        return LoadedHTTPMCPIntegrations(
            integrations={},
            tool_policies_by_integration_id={},
            http_ref_by_integration_id={},
            secrets_by_integration_id={},
        )

    unique_ids = list(dict.fromkeys(integration_ids))
    async with AgentPresetService.with_session(role=role) as svc:
        integrations = await svc.load_mcp_integrations(set(unique_ids))
        tool_policies_by_integration_id = svc.mcp_tool_policies(integrations.values())
        http_ref_by_integration_id = _resolve_http_refs_by_integration_id(
            svc, unique_ids, integrations
        )
        secrets_by_integration_id: dict[uuid.UUID, dict[str, str] | None] = {}
        for integration_id in unique_ids:
            if str(integration_id) not in http_ref_by_integration_id:
                continue
            integration = integrations.get(integration_id)
            if integration is None:
                continue
            try:
                secrets = await svc.resolve_loaded_mcp_integration_secrets(integration)
            except (ValueError, MCPSecretResolutionError):
                secrets = None
            secrets_by_integration_id[integration_id] = secrets

    return LoadedHTTPMCPIntegrations(
        integrations=integrations,
        tool_policies_by_integration_id=tool_policies_by_integration_id,
        http_ref_by_integration_id=http_ref_by_integration_id,
        secrets_by_integration_id=secrets_by_integration_id,
    )


class HTTPMCPCompileCoordinator:
    """Deduplicate HTTP MCP hydration, tunnels, and discovery across scopes.

    Scoped strictly to a single ``build_agent_tool_definitions`` invocation.
    Resolved secrets and minted tunnel proxy URLs are cleared in ``finally``.
    """

    def __init__(
        self,
        *,
        role: Role,
        integration_ids: frozenset[uuid.UUID],
    ) -> None:
        self._role = role
        self._integration_ids = integration_ids
        self._load_lock = asyncio.Lock()
        self._loaded: LoadedHTTPMCPMetadata | None = None
        self._secret_locks: dict[uuid.UUID, asyncio.Lock] = {}
        self._secrets_by_integration_id: dict[uuid.UUID, dict[str, str] | None] = {}
        self._tunnel_locks: dict[tuple[uuid.UUID, str], asyncio.Lock] = {}
        self._tunnel_outcomes: dict[tuple[uuid.UUID, str], str | Exception] = {}
        self._inline_inflight: dict[
            _InlineCompileDiscoveryKey, _InlineInflightDiscovery
        ] = {}
        self._discovery_outcomes: dict[
            _CompileDiscoveryKey, _CompiledServerDiscoveryOutcome
        ] = {}

    async def load_integrations(self) -> LoadedHTTPMCPMetadata:
        """Load all unique HTTP MCP rows across scopes in one DB query.

        Secret resolution runs separately per integration so independent scopes
        do not serialize behind each other's OAuth refreshes or secret lookups.
        """
        if self._loaded is not None:
            return self._loaded
        async with self._load_lock:
            if self._loaded is not None:
                return self._loaded
            if not self._integration_ids:
                self._loaded = LoadedHTTPMCPMetadata(
                    integrations={},
                    tool_policies_by_integration_id={},
                    http_ref_by_integration_id={},
                )
                return self._loaded

            ordered_ids = sorted(self._integration_ids)
            async with AgentPresetService.with_session(role=self._role) as svc:
                integrations = await svc.load_mcp_integrations(
                    set(self._integration_ids)
                )
                tool_policies_by_integration_id = svc.mcp_tool_policies(
                    integrations.values()
                )
                http_ref_by_integration_id = _resolve_http_refs_by_integration_id(
                    svc, ordered_ids, integrations
                )

            self._loaded = LoadedHTTPMCPMetadata(
                integrations=integrations,
                tool_policies_by_integration_id=tool_policies_by_integration_id,
                http_ref_by_integration_id=http_ref_by_integration_id,
            )
            return self._loaded

    async def resolve_integration_secrets(
        self, integration_id: uuid.UUID
    ) -> dict[str, str] | None:
        """Resolve secrets once per unique integration without serializing peers."""
        if integration_id in self._secrets_by_integration_id:
            return self._secrets_by_integration_id[integration_id]

        loaded = await self.load_integrations()
        lock = self._secret_locks.setdefault(integration_id, asyncio.Lock())
        async with lock:
            if integration_id in self._secrets_by_integration_id:
                return self._secrets_by_integration_id[integration_id]
            integration = loaded.integrations.get(integration_id)
            if (
                integration is None
                or str(integration_id) not in loaded.http_ref_by_integration_id
            ):
                self._secrets_by_integration_id[integration_id] = None
                return None

            async with AgentPresetService.with_session(role=self._role) as svc:
                try:
                    secrets = await svc.resolve_loaded_mcp_integration_secrets(
                        integration
                    )
                except (ValueError, MCPSecretResolutionError):
                    secrets = None
            self._secrets_by_integration_id[integration_id] = secrets
            return secrets

    async def resolve_tunnel_proxy(
        self,
        *,
        tunnel_id: uuid.UUID,
        subject: str,
    ) -> str:
        key = (tunnel_id, subject)
        if (cached := self._tunnel_outcomes.get(key)) is not None:
            if isinstance(cached, Exception):
                raise cached
            return cached

        lock = self._tunnel_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if (cached := self._tunnel_outcomes.get(key)) is not None:
                if isinstance(cached, Exception):
                    raise cached
                return cached
            if self._role.workspace_id is None or self._role.organization_id is None:
                error = ValueError("MCP tunnels require a workspace role")
                self._tunnel_outcomes[key] = error
                raise error
            try:
                proxy_url = await mcp_tunnel.resolve_mcp_tunnel_proxy(
                    workspace_id=self._role.workspace_id,
                    organization_id=self._role.organization_id,
                    tunnel_id=tunnel_id,
                    subject=subject,
                )
            except (ValueError, MCPConfigurationError) as exc:
                self._tunnel_outcomes[key] = exc
                raise
            self._tunnel_outcomes[key] = proxy_url
            return proxy_url

    async def discover_servers(
        self,
        servers: list[MCPHttpServerConfig],
        *,
        cache_keys: Mapping[str, UserMCPDiscoveryCacheKey],
        fail_on_error: bool,
    ) -> dict[str, MCPToolDefinition]:
        if not servers:
            return await user_client.discover_user_mcp_tools(
                [], fail_on_error=fail_on_error
            )

        loop = asyncio.get_running_loop()
        # Each scope gets its own concurrency slots and discovery budget
        # starting once that scope finishes hydrating credentials/tunnels,
        # matching independent scopes while sharing single-flight RPCs.
        slots = asyncio.Semaphore(user_client.MCP_DISCOVERY_CONCURRENCY)
        scope_deadline = loop.time() + user_client.MCP_DISCOVERY_TIMEOUT_SECONDS
        scope_budget_exhausted = False

        async def _discover_one(
            server: MCPHttpServerConfig,
        ) -> _CompiledServerDiscoveryOutcome:
            nonlocal scope_budget_exhausted
            server_name = server["name"]
            cache_key = cache_keys.get(server_name)
            if cache_key is not None:
                dedup_key: _CompileDiscoveryKey = cache_key
                inline_key: _InlineCompileDiscoveryKey | None = None
            else:
                inline_key = _InlineCompileDiscoveryKey(
                    server_name=server_name,
                    url=server["url"],
                    transport=server.get("transport", "http"),
                    timeout=server.get("timeout"),
                    headers_digest=compute_headers_digest(server.get("headers")),
                )
                dedup_key = inline_key
            if (existing := self._discovery_outcomes.get(dedup_key)) is not None:
                return existing

            hit_scope_budget = False
            started_fetch = False

            async def _fetch_after_slot() -> dict[str, MCPToolDefinition]:
                nonlocal scope_budget_exhausted, hit_scope_budget, started_fetch
                hit_scope_budget = False
                if scope_budget_exhausted or loop.time() >= scope_deadline:
                    hit_scope_budget = True
                    raise UserMCPDiscoveryBudgetExceededError(server_name)
                started_fetch = True
                budget_timeout = asyncio.timeout_at(scope_deadline)
                try:
                    async with budget_timeout:
                        return await user_client.discover_user_mcp_tools(
                            [server], fail_on_error=True
                        )
                except TimeoutError as exc:
                    raise UserMCPDiscoveryTimeoutError(server_name) from exc
                finally:
                    if budget_timeout.expired():
                        scope_budget_exhausted = True
                        hit_scope_budget = True

            if cache_key is not None:
                # Integration-backed servers rely on USER_MCP_DISCOVERY_CACHE
                # single-flight directly (no per-key compile lock) so a scope
                # queued on its own slots never stalls an idle peer scope on a
                # shared server.
                try:
                    # Warm hits bypass the network deadline and slots.
                    if (cached := USER_MCP_DISCOVERY_CACHE.get(cache_key)) is not None:
                        definitions = cached
                    else:
                        wait_timeout = asyncio.timeout_at(scope_deadline)
                        try:
                            async with wait_timeout:
                                definitions = (
                                    await USER_MCP_DISCOVERY_CACHE.get_or_discover(
                                        cache_key,
                                        _fetch_after_slot,
                                        slots=slots,
                                        share_error=lambda exc: (
                                            not hit_scope_budget
                                            and not isinstance(
                                                exc,
                                                UserMCPDiscoveryBudgetExceededError,
                                            )
                                        ),
                                    )
                                )
                        except TimeoutError as exc:
                            if wait_timeout.expired() and not started_fetch:
                                raise UserMCPDiscoveryBudgetExceededError(
                                    server_name
                                ) from exc
                            raise UserMCPDiscoveryTimeoutError(server_name) from exc
                        finally:
                            if wait_timeout.expired():
                                scope_budget_exhausted = True
                                hit_scope_budget = True
                except Exception as exc:
                    outcome = _CompiledServerDiscoveryOutcome(
                        error=user_client._typed_discovery_error(server_name, exc)
                    )
                else:
                    outcome = _CompiledServerDiscoveryOutcome(definitions=definitions)
                if not hit_scope_budget:
                    self._discovery_outcomes[dedup_key] = outcome
                return outcome

            assert inline_key is not None
            # Inline servers use the same slot-before-leadership single-flight
            # protocol so a busy scope queued on its own slots never stalls an
            # idle peer scope waiting on a shared inline server.
            while True:
                if (existing := self._discovery_outcomes.get(inline_key)) is not None:
                    return existing
                if (inflight := self._inline_inflight.get(inline_key)) is not None:
                    wait_timeout = asyncio.timeout_at(scope_deadline)
                    try:
                        async with wait_timeout:
                            await inflight.done.wait()
                    except TimeoutError:
                        return _CompiledServerDiscoveryOutcome(
                            error=UserMCPDiscoveryBudgetExceededError(server_name)
                        )
                    finally:
                        if wait_timeout.expired():
                            scope_budget_exhausted = True
                            hit_scope_budget = True
                    if inflight.outcome is not None:
                        return inflight.outcome
                    continue

                if scope_budget_exhausted or loop.time() >= scope_deadline:
                    return _CompiledServerDiscoveryOutcome(
                        error=UserMCPDiscoveryBudgetExceededError(server_name)
                    )

                wait_timeout = asyncio.timeout_at(scope_deadline)
                try:
                    async with wait_timeout:
                        await slots.acquire()
                except TimeoutError:
                    return _CompiledServerDiscoveryOutcome(
                        error=UserMCPDiscoveryBudgetExceededError(server_name)
                    )
                finally:
                    if wait_timeout.expired():
                        scope_budget_exhausted = True
                        hit_scope_budget = True

                peer_inflight: _InlineInflightDiscovery | None = None
                try:
                    if (
                        existing := self._discovery_outcomes.get(inline_key)
                    ) is not None:
                        return existing
                    if (
                        existing_inflight := self._inline_inflight.get(inline_key)
                    ) is not None:
                        peer_inflight = existing_inflight
                    else:
                        inflight = _InlineInflightDiscovery(done=asyncio.Event())
                        self._inline_inflight[inline_key] = inflight
                        try:
                            try:
                                definitions = await _fetch_after_slot()
                            except Exception as exc:
                                outcome = _CompiledServerDiscoveryOutcome(
                                    error=user_client._typed_discovery_error(
                                        server_name, exc
                                    )
                                )
                            else:
                                outcome = _CompiledServerDiscoveryOutcome(
                                    definitions=definitions
                                )
                            if not hit_scope_budget:
                                self._discovery_outcomes[inline_key] = outcome
                                inflight.outcome = outcome
                            return outcome
                        finally:
                            if self._inline_inflight.get(inline_key) is inflight:
                                del self._inline_inflight[inline_key]
                            inflight.done.set()
                finally:
                    slots.release()

                if peer_inflight is not None:
                    wait_timeout = asyncio.timeout_at(scope_deadline)
                    try:
                        async with wait_timeout:
                            await peer_inflight.done.wait()
                    except TimeoutError:
                        return _CompiledServerDiscoveryOutcome(
                            error=UserMCPDiscoveryBudgetExceededError(server_name)
                        )
                    finally:
                        if wait_timeout.expired():
                            scope_budget_exhausted = True
                            hit_scope_budget = True
                    if peer_inflight.outcome is not None:
                        return peer_inflight.outcome
                    continue

        async def _discover_for_scope(
            server: MCPHttpServerConfig,
        ) -> _CompiledServerDiscoveryOutcome:
            outcome = await _discover_one(server)
            if fail_on_error and outcome.error is not None:
                raise user_client._typed_discovery_error(server["name"], outcome.error)
            return outcome

        outcomes = await gather_or_cancel(
            *(_discover_for_scope(server) for server in servers)
        )
        merged: dict[str, MCPToolDefinition] = {}
        for server, outcome in zip(servers, outcomes, strict=True):
            if outcome.error is not None:
                logger.warning(
                    "Skipping user MCP server after discovery failure",
                    server_name=server["name"],
                    error_type=type(outcome.error).__name__,
                )
                continue
            if outcome.definitions:
                merged.update(clone_tool_definitions(outcome.definitions))
        return merged

    def clear_secrets(self) -> None:
        self._loaded = None
        self._secrets_by_integration_id.clear()
        self._tunnel_outcomes.clear()


def build_http_mcp_compile_coordinator(
    scopes: Sequence[_ScopeWithMCPServers],
    *,
    role: Role,
) -> HTTPMCPCompileCoordinator | None:
    """Create a cross-scope coordinator when multiple scopes use HTTP MCP servers."""
    if len(scopes) <= 1:
        return None
    has_http_servers = False
    integration_ids: set[uuid.UUID] = set()
    for scope in scopes:
        for cfg in scope.mcp_servers or ():
            if not is_http_mcp_server(cfg):
                continue
            has_http_servers = True
            if integration_id_str := cfg.get("id"):
                try:
                    integration_ids.add(uuid.UUID(integration_id_str))
                except ValueError:
                    continue
    if not has_http_servers:
        return None
    return HTTPMCPCompileCoordinator(
        role=role,
        integration_ids=frozenset(integration_ids),
    )
