"""Compile-scoped deduplication for HTTP user-MCP integration hydration."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from tracecat.agent.common.types import (
    MCPHttpServerConfig,
    MCPServerConfig,
    is_http_mcp_server,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.auth.types import Role
from tracecat.exceptions import TracecatValidationError
from tracecat.integrations import mcp_tunnel
from tracecat.integrations.mcp_validation import (
    MCPConfigurationError,
    MCPSecretResolutionError,
)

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


class HTTPMCPCompileCoordinator:
    """Deduplicate HTTP MCP DB loads, secret resolution, and tunnel minting across scopes.

    Scoped strictly to a single ``build_agent_tool_definitions`` invocation.
    Resolved secrets and minted tunnel proxy URLs are cleared in ``finally``.
    Discovery deduplication itself lives in ``USER_MCP_DISCOVERY_CACHE``.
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

    async def load_integrations(self) -> LoadedHTTPMCPMetadata:
        """Load all unique HTTP MCP rows across scopes in one DB query."""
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

    def clear_secrets(self) -> None:
        self._loaded = None
        self._secrets_by_integration_id.clear()
        self._tunnel_outcomes.clear()


def build_http_mcp_compile_coordinator(
    scopes: Sequence[_ScopeWithMCPServers],
    *,
    role: Role,
) -> HTTPMCPCompileCoordinator | None:
    """Create a cross-scope coordinator when multiple scopes use HTTP MCP integrations."""
    if len(scopes) <= 1:
        return None
    integration_ids: set[uuid.UUID] = set()
    for scope in scopes:
        for cfg in scope.mcp_servers or ():
            if not is_http_mcp_server(cfg):
                continue
            if integration_id_str := cfg.get("id"):
                try:
                    integration_ids.add(uuid.UUID(integration_id_str))
                except ValueError:
                    continue
    if not integration_ids:
        return None
    return HTTPMCPCompileCoordinator(
        role=role,
        integration_ids=frozenset(integration_ids),
    )
