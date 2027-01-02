"""Trusted MCP server for Tracecat agent.

This FastMCP server exposes a token-scoped catalog of concrete registry,
internal, and user MCP tools. It runs outside the sandbox with full network
access.

Run with uvicorn on a Unix socket:
    uvicorn tracecat.agent.mcp.trusted_server:app --uds /run/tracecat/mcp.sock

All action execution uses nsjail sandboxing. To test locally, run in a
Docker container with nsjail installed (e.g., the executor image).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

import orjson
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.tools.base import Tool, ToolResult
from fastmcp.utilities.versions import VersionSpec
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import select
from temporalio.exceptions import is_cancelled_exception

from tracecat.agent.backends.base import AgentBackend
from tracecat.agent.backends.registry import find_agent_backend
from tracecat.agent.common.types import (
    MCPHttpServerConfig,
    MCPToolDefinition,
    is_http_mcp_server,
    is_stdio_mcp_server,
)
from tracecat.agent.mcp.executor import (
    ActionExecutionError,
    ActionNotAllowedError,
    execute_action,
)
from tracecat.agent.mcp.internal_tools import (
    INTERNAL_TOOL_HANDLERS,
    InternalToolError,
    get_builder_internal_tool_definitions,
)
from tracecat.agent.mcp.metadata import (
    build_registry_tool_schema,
    extract_proxy_tool_call_id,
    strip_proxy_tool_metadata,
)
from tracecat.agent.mcp.plugin_tools import (
    plugin_internal_tool_handler,
    plugin_internal_tools,
)
from tracecat.agent.mcp.stdio_runner import (
    StdioMCPCallUnsupportedError,
    StdioMCPServer,
    stdio_mcp_tool_definition,
    usable_stdio_mcp_tools,
)
from tracecat.agent.mcp.types import (
    CachedToolCatalog,
    ToolCacheKeyPayload,
)
from tracecat.agent.mcp.user_client import UserMCPClient
from tracecat.agent.mcp.utils import (
    action_name_to_mcp_tool_name,
    canonical_mcp_tool_name,
    fetch_tool_definitions,
    fetch_tool_definitions_for_lock,
    flatten_mcp_content_blocks,
    mcp_tool_name_to_action_name,
    normalize_mcp_tool_name,
    strip_tracecat_registry_server_prefix,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.resources.tools import (
    list_resource_tools,
    resolve_resource_tool_call,
)
from tracecat.agent.tokens import MCPTokenClaims, UserMCPServerClaim, verify_mcp_token
from tracecat.agent.tool_search import (
    ALWAYS_LOAD_MAX_TOOLS,
    ANTHROPIC_ALWAYS_LOAD_META_KEY,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.concurrency import gather_or_cancel
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session_context_manager
from tracecat.db.models import AgentSession
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    ExecutionError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.integrations.mcp_tunnel import resolve_mcp_tunnel_proxy
from tracecat.integrations.mcp_validation import (
    MCPConfigurationError,
    MCPSecretResolutionError,
)
from tracecat.integrations.schemas import MCPToolSummary
from tracecat.logger import logger
from tracecat.registry.constants import ReservedToolNamespace, reserved_tool_namespace
from tracecat.registry.lock.service import RegistryLockService
from tracecat.triage.agent.capture import is_triage_session, record_tool_call

if TYPE_CHECKING:
    from tracecat.db.models import MCPIntegration

_TOKEN_TOOL_CACHE_MAX_SIZE = 256
_LOCKED_TOOL_CACHE_TTL_SECONDS = 60.0
_USER_MCP_DISCOVERY_CACHE_TTL_SECONDS = 45.0
_USER_MCP_DISCOVERY_CACHE_MAX_SIZE = 512


class _UserMCPDiscoveryCacheKey(NamedTuple):
    workspace_id: uuid.UUID | None
    integration_id: str | None
    tunnel_id: str | None
    server_name: str
    url: str
    transport: str
    timeout: int | None
    headers_digest: str


@dataclass(frozen=True, slots=True)
class _UserMCPDiscoveryCacheEntry:
    expires_at: float
    definitions: dict[str, MCPToolDefinition]


_USER_MCP_DISCOVERY_CACHE: dict[
    _UserMCPDiscoveryCacheKey,
    _UserMCPDiscoveryCacheEntry,
] = {}
_USER_MCP_DISCOVERY_CACHE_LOCK = asyncio.Lock()


@dataclass(frozen=True, slots=True)
class _StdioMCPTarget:
    """A claimed stdio MCP server, loaded from its workspace-scoped row."""

    server: StdioMCPServer
    tools: dict[str, MCPToolSummary]
    """The saved tool list from the integration's last verification."""
    env: dict[str, str] | None = field(default=None, repr=False)
    """The resolved process env, credentials included. Set only for calls."""

    def active_tool(self, tool_name: str) -> MCPToolSummary | None:
        tool = self.tools.get(tool_name)
        if tool is None or not tool.enabled or tool.status != "available":
            return None
        return tool


class TracecatScopedTool(Tool):
    """A concrete token-scoped tool exposed by the trusted MCP server."""

    claims: SkipJsonSchema[MCPTokenClaims | None] = Field(default=None, exclude=True)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Execute the concrete tool using the request's verified claims."""
        if self.claims is None:
            raise ToolError("Authentication failed")
        result = await call_token_scoped_tool(self.name, arguments, self.claims)
        return ToolResult(content=result)


def _strip_claims(tool: Tool) -> Tool:
    """Return a claim-free tool copy safe to store in the scope cache."""
    if isinstance(tool, TracecatScopedTool):
        return tool.model_copy(update={"claims": None})
    return tool


def _bind_claims(tool: Tool, claims: MCPTokenClaims) -> Tool:
    """Bind the current request's verified claims to a cached tool."""
    if isinstance(tool, TracecatScopedTool):
        return tool.model_copy(update={"claims": claims})
    return tool


def _tool_cache_key(claims: MCPTokenClaims) -> str:
    """Deterministic SHA-256 digest of the catalog-determining scope claims.

    Excludes per-slice and per-request identity claims (``iat``, ``exp``,
    ``session_id``, ``user_id``, ``parent_agent_workflow_id``,
    ``parent_agent_run_id``, ``environment``, ``tool_tunnels``,
    ``internal_tool_context``) so consecutive slices with the same tool scope
    share cached tool definitions. Execution always binds the current request's
    freshly verified claims before running a tool.
    """
    payload: ToolCacheKeyPayload = {
        "organization_id": str(claims.organization_id),
        "workspace_id": str(claims.workspace_id),
        "allowed_actions": list(dict.fromkeys(claims.allowed_actions)),
        "deferred_actions": list(dict.fromkeys(claims.deferred_actions)),
        "allowed_internal_tools": list(dict.fromkeys(claims.allowed_internal_tools)),
        "always_load_actions": list(
            dict.fromkeys(claims.always_load_actions[:ALWAYS_LOAD_MAX_TOOLS])
        ),
        "registry_lock": (
            claims.registry_lock.model_dump(mode="json")
            if claims.registry_lock is not None
            else None
        ),
        "resource_grants": {
            name: grant.model_dump(mode="json")
            for name, grant in sorted(claims.resource_grants.items())
        },
        "user_mcp_servers": [
            {
                "name": server.name,
                "id": str(server.id) if server.id is not None else None,
                "url": server.url,
                "transport": server.transport,
                "timeout": server.timeout,
                "headers_digest": _user_mcp_headers_digest(server.headers),
            }
            for server in sorted(
                claims.user_mcp_servers,
                key=lambda s: (
                    s.name,
                    str(s.id or ""),
                    s.url or "",
                    s.transport,
                    s.timeout or -1,
                    _user_mcp_headers_digest(s.headers),
                ),
            )
        ],
    }
    return hashlib.sha256(
        orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _tool_cache_expires_at(claims: MCPTokenClaims) -> float:
    """Bound cache lifetime for both mutable workspace scopes and locked registries.

    Locked scopes still use a bounded TTL (matching the registry resolver's
    version-row recheck window) so a registry force-synced under the same
    version string does not pin outdated tool schemas indefinitely.
    """
    ttl = (
        _USER_MCP_DISCOVERY_CACHE_TTL_SECONDS
        if claims.user_mcp_servers
        or claims.resource_grants
        or claims.registry_lock is None
        else _LOCKED_TOOL_CACHE_TTL_SECONDS
    )
    return time.monotonic() + ttl


class UnavailableUserMCPTool(Tool):
    """A placeholder for an expected user MCP tool that is unavailable now."""

    error_message: SkipJsonSchema[str] = Field(exclude=True)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        del arguments
        raise ToolError(self.error_message)


class TokenScopedFastMCP(FastMCP[None]):
    """FastMCP server whose visible tools are derived from the caller token."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._tool_cache: OrderedDict[str, CachedToolCatalog] = OrderedDict()

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        version: VersionSpec | None = None,
        run_middleware: bool = True,
    ) -> ToolResult:
        # Tool lookup builds the token's catalog, which resolves user MCP
        # credentials and runs remote discovery. Refuse before it.
        _refuse_deferred_call(name)
        return await super().call_tool(
            name, arguments, version=version, run_middleware=run_middleware
        )

    async def _catalog_from_request(
        self,
    ) -> tuple[CachedToolCatalog, MCPTokenClaims]:
        authorization = _authorization_header_from_request()
        if authorization is None:
            raise ToolError("Authentication failed")
        claims = _claims_from_authorization_header(authorization)
        cache_key = _tool_cache_key(claims)
        if (cached := self._tool_cache.get(cache_key)) is not None:
            if time.monotonic() < cached.expires_at:
                self._tool_cache.move_to_end(cache_key)
                return cached, claims
            del self._tool_cache[cache_key]

        build = await _build_token_scoped_tools(claims)
        stripped = tuple(_strip_claims(tool) for tool in build.tools)
        catalog = CachedToolCatalog(
            tools=tuple(
                tool for tool in stripped if tool.name not in build.hidden_tool_names
            ),
            by_name={tool.name: tool for tool in stripped},
            expires_at=_tool_cache_expires_at(claims),
        )
        # Degraded catalogs must not be pinned in the scope cache: the next
        # listing should retry unavailable/missing user MCP tools instead of
        # serving placeholders until expiry or restart.
        if build.cacheable:
            self._tool_cache[cache_key] = catalog
            self._tool_cache.move_to_end(cache_key)
            while len(self._tool_cache) > _TOKEN_TOOL_CACHE_MAX_SIZE:
                self._tool_cache.popitem(last=False)
        return catalog, claims

    async def _tools_from_request(self) -> list[Tool]:
        catalog, claims = await self._catalog_from_request()
        return [_bind_claims(tool, claims) for tool in catalog.tools]

    async def list_tools(self, *, run_middleware: bool = True) -> Sequence[Tool]:
        del run_middleware
        catalog, _claims = await self._catalog_from_request()
        return list(catalog.tools)

    async def get_tool(
        self,
        name: str,
        version: VersionSpec | None = None,
    ) -> Tool | None:
        del version
        catalog, claims = await self._catalog_from_request()
        tool = catalog.by_name.get(name)
        return None if tool is None else _bind_claims(tool, claims)


mcp = TokenScopedFastMCP("tracecat-actions")


def _set_role_context(claims: MCPTokenClaims) -> Role:
    """Construct Role from claims and set the context variable.

    This must be called before any service that requires organization context.
    """
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=claims.workspace_id,
        organization_id=claims.organization_id,
        user_id=claims.user_id,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-mcp"],
    )
    ctx_role.set(role)
    return role


def _safe_error_type(exc: Exception) -> str:
    """Return only the exception class name for log-safe reporting."""
    return type(exc).__name__


def _safe_user_mcp_error_summary(exc: Exception) -> str:
    """Summarize user MCP discovery errors without secret-bearing details."""
    if isinstance(exc.__cause__, MCPSecretResolutionError):
        return f"{type(exc).__name__}(cause=MCPSecretResolutionError)"
    return type(exc).__name__


def _user_mcp_discovery_cache_key(
    config: MCPHttpServerConfig,
    workspace_id: uuid.UUID | None,
) -> _UserMCPDiscoveryCacheKey:
    # Key on the resolved config as well as the integration id: an edit to an
    # integration's URL or credentials (same id/name) must miss the cache
    # immediately instead of serving the previous endpoint's tools for a TTL.
    # The same URL can reach different servers through different tunnels, so
    # workspace and tunnel identity are part of the key too.
    return _UserMCPDiscoveryCacheKey(
        workspace_id=workspace_id,
        integration_id=config.get("id"),
        tunnel_id=config.get("tunnel_id"),
        server_name=config["name"],
        url=config["url"],
        transport=config.get("transport", "http"),
        timeout=config.get("timeout"),
        headers_digest=_user_mcp_headers_digest(config.get("headers")),
    )


def _user_mcp_headers_digest(headers: dict[str, str] | None) -> str:
    digest = hashlib.sha256()
    for name, value in sorted(
        (name.lower(), value) for name, value in (headers or {}).items()
    ):
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(value.encode())
        digest.update(b"\0")
    return digest.hexdigest()


def _evict_user_mcp_discovery_cache(now: float) -> None:
    expired_keys = [
        key
        for key, entry in _USER_MCP_DISCOVERY_CACHE.items()
        if entry.expires_at <= now
    ]
    for key in expired_keys:
        _USER_MCP_DISCOVERY_CACHE.pop(key, None)

    overflow_count = len(_USER_MCP_DISCOVERY_CACHE) - _USER_MCP_DISCOVERY_CACHE_MAX_SIZE
    if overflow_count <= 0:
        return
    for key in list(_USER_MCP_DISCOVERY_CACHE)[:overflow_count]:
        _USER_MCP_DISCOVERY_CACHE.pop(key, None)


async def _get_cached_user_mcp_discovery(
    config: MCPHttpServerConfig,
    workspace_id: uuid.UUID | None,
) -> dict[str, MCPToolDefinition] | None:
    now = time.monotonic()
    cache_key = _user_mcp_discovery_cache_key(config, workspace_id)
    async with _USER_MCP_DISCOVERY_CACHE_LOCK:
        _evict_user_mcp_discovery_cache(now)
        if entry := _USER_MCP_DISCOVERY_CACHE.get(cache_key):
            return dict(entry.definitions)
    return None


async def _set_cached_user_mcp_discovery(
    config: MCPHttpServerConfig,
    workspace_id: uuid.UUID | None,
    definitions: dict[str, MCPToolDefinition],
) -> None:
    now = time.monotonic()
    cache_key = _user_mcp_discovery_cache_key(config, workspace_id)
    entry = _UserMCPDiscoveryCacheEntry(
        expires_at=now + _USER_MCP_DISCOVERY_CACHE_TTL_SECONDS,
        definitions=dict(definitions),
    )
    async with _USER_MCP_DISCOVERY_CACHE_LOCK:
        _evict_user_mcp_discovery_cache(now)
        _USER_MCP_DISCOVERY_CACHE[cache_key] = entry


def _user_mcp_definitions_for_server(
    definitions: dict[str, MCPToolDefinition],
    server_name: str,
) -> dict[str, MCPToolDefinition]:
    prefix = f"mcp__{server_name}__"
    return {
        name: definition
        for name, definition in definitions.items()
        if name.startswith(prefix)
    }


def _claims_from_token(token: str) -> MCPTokenClaims:
    """Verify an MCP token and return claims."""
    try:
        return verify_mcp_token(token)
    except ValueError as e:
        logger.warning("MCP token verification failed", error_type=_safe_error_type(e))
        raise ToolError("Authentication failed") from None


def _claims_from_authorization_header(authorization: str | None) -> MCPTokenClaims:
    """Verify a bearer authorization header and return MCP claims."""
    if not authorization:
        raise ToolError("Authentication failed")

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise ToolError("Authentication failed")

    return _claims_from_token(token)


def _authorization_header_from_request() -> str | None:
    headers = get_http_headers(include={"authorization"})
    return headers.get("authorization")


def _refuse_deferred_call(tool_name: str) -> None:
    """Refuse a deferred or ambiguously named call using only the request's token."""
    claims = _claims_from_authorization_header(_authorization_header_from_request())
    try:
        action_name = canonical_mcp_tool_name(tool_name)
    except ValueError as e:
        # Listed names never use the ambiguous dotted user MCP spelling.
        raise ToolError(str(e)) from e
    _refuse_deferred_action(action_name, claims)


def _listed_action_names(claims: MCPTokenClaims) -> list[str]:
    """Actions the token may discover: executable ones, then deferred ones."""
    return list(dict.fromkeys([*claims.allowed_actions, *claims.deferred_actions]))


def _registry_action_names(claims: MCPTokenClaims) -> list[str]:
    return [
        name
        for name in _listed_action_names(claims)
        if reserved_tool_namespace(name) is None
        and UserMCPClient.parse_user_mcp_tool_name(name) is None
    ]


def _internal_tool_names(claims: MCPTokenClaims) -> list[str]:
    names: list[str] = []
    for name in [*claims.allowed_internal_tools, *claims.deferred_actions]:
        is_internal = reserved_tool_namespace(name) == ReservedToolNamespace.INTERNAL
        if is_internal and name not in names:
            names.append(name)
    return names


def _user_mcp_tool_names(claims: MCPTokenClaims) -> set[str]:
    return {
        name
        for name in _listed_action_names(claims)
        if UserMCPClient.parse_user_mcp_tool_name(name) is not None
    }


def _legacy_user_mcp_config(server: UserMCPServerClaim) -> MCPHttpServerConfig:
    if not server.url:
        raise ToolError(f"User MCP server '{server.name}' missing url")
    config: MCPHttpServerConfig = {
        "type": "http",
        "name": server.name,
        "url": server.url,
        "transport": server.transport,
        "headers": server.headers,
    }
    if server.timeout is not None:
        config["timeout"] = server.timeout
    return config


async def _resolve_loaded_user_mcp_config(
    ref: UserMCPServerClaim,
    integration_id: uuid.UUID,
    role: Role,
    *,
    svc: AgentPresetService,
    integration: MCPIntegration | None,
    resolve_stdio_env: bool = False,
) -> MCPHttpServerConfig | _StdioMCPTarget:
    """Resolve one preloaded integration-backed user MCP claim."""
    try:
        if integration is None:
            raise ToolError(
                f"MCP integration {integration_id} is unavailable: "
                "not found in this workspace"
            )
        metadata = svc.mcp_integration_refs(
            [str(integration_id)], {integration_id: integration}
        )[0]
        if is_stdio_mcp_server(metadata):
            snapshot = await svc.resolve_stdio_mcp_integration(
                integration, resolve_env=resolve_stdio_env
            )
            if snapshot is None or role.workspace_id is None:
                raise ToolError(f"MCP integration {integration_id} not found")
            return _StdioMCPTarget(
                server=StdioMCPServer(
                    workspace_id=role.workspace_id,
                    mcp_integration_id=integration_id,
                    name=ref.name,
                    command=snapshot.config["command"],
                    args=tuple(snapshot.config.get("args") or ()),
                    timeout=snapshot.config.get("timeout"),
                ),
                tools=snapshot.tools,
                env=snapshot.env,
            )
        if not is_http_mcp_server(metadata):
            raise ToolError(f"User MCP server '{ref.name}' is not an HTTP server")
        secrets = await svc.resolve_loaded_mcp_integration_secrets(integration)
    except ToolError:
        raise
    except MCPSecretResolutionError as e:
        raise ToolError(
            f"Credentials for MCP server '{ref.name}' could not be resolved"
        ) from e
    except (TracecatValidationError, TracecatNotFoundError) as e:
        raise ToolError(
            f"MCP integration {integration_id} is unavailable: {e}"
        ) from None
    except Exception:
        logger.exception(
            "Unexpected error resolving MCP integration",
            mcp_integration_id=str(integration_id),
            server_name=ref.name,
        )
        raise ToolError(
            f"MCP integration {integration_id} could not be resolved"
        ) from None

    config: MCPHttpServerConfig = {
        "type": "http",
        # Keep the runtime routing key stable. The DB row's display name may
        # change after tool discovery, but the runtime still calls the claimed
        # server name.
        "name": ref.name,
        "url": metadata["url"],
        "transport": metadata.get("transport", "http"),
        "headers": secrets or {},
        "id": str(integration_id),
    }
    timeout = metadata.get("timeout")
    if timeout is not None:
        config["timeout"] = timeout
    if tunnel_id := metadata.get("tunnel_id"):
        config["tunnel_id"] = tunnel_id
    return config


async def _attach_user_mcp_tunnel_proxy(
    config: MCPHttpServerConfig,
    ref: UserMCPServerClaim,
    integration_id: uuid.UUID,
    role: Role,
) -> MCPHttpServerConfig:
    """Return an HTTP MCP config with its resolved tunnel proxy URL attached."""
    tunnel_id = config.get("tunnel_id")
    if not tunnel_id:
        return config
    if role.workspace_id is None or role.organization_id is None:
        raise ToolError(f"MCP server '{ref.name}' tunnel cannot be used")
    try:
        tunnel_proxy = await resolve_mcp_tunnel_proxy(
            workspace_id=role.workspace_id,
            organization_id=role.organization_id,
            tunnel_id=uuid.UUID(tunnel_id),
            subject=f"mcp_integration:{integration_id}",
        )
    except (MCPConfigurationError, ValueError) as e:
        raise ToolError(str(e)) from None
    return {**config, "tunnel_proxy": tunnel_proxy}


async def _resolve_user_mcp_config(
    ref: UserMCPServerClaim,
    role: Role,
    *,
    resolve_stdio_env: bool = False,
) -> MCPHttpServerConfig | _StdioMCPTarget:
    """Resolve a user MCP claim into an executable HTTP config or stdio target.

    A stdio target carries its env only when ``resolve_stdio_env`` is set:
    calls need it, listing doesn't. Its command, tool policy and env come
    from one row read.
    """
    if ref.id is None:
        # Legacy replay path: in-flight tokens minted before the refs-only
        # cutover. Use the inline url/headers from the claim. New tokens
        # carry ``id`` and re-resolve secrets below.
        return _legacy_user_mcp_config(ref)

    integration_id = ref.id
    try:
        async with AgentPresetService.with_session(role=role) as svc:
            # One workspace-scoped row read gives the address, the command,
            # the tool policy and the credentials together.
            integration = (await svc.load_mcp_integrations([integration_id])).get(
                integration_id
            )
            resolved = await _resolve_loaded_user_mcp_config(
                ref,
                integration_id,
                role,
                svc=svc,
                integration=integration,
                resolve_stdio_env=resolve_stdio_env,
            )
    except ToolError:
        raise
    except Exception:
        logger.exception(
            "Unexpected error resolving MCP integration",
            mcp_integration_id=str(integration_id),
            server_name=ref.name,
        )
        raise ToolError(
            f"MCP integration {integration_id} could not be resolved"
        ) from None

    if isinstance(resolved, _StdioMCPTarget):
        return resolved
    return await _attach_user_mcp_tunnel_proxy(resolved, ref, integration_id, role)


async def _resolve_user_mcp_configs(
    servers: Sequence[UserMCPServerClaim],
    role: Role,
) -> tuple[list[MCPHttpServerConfig | _StdioMCPTarget], dict[str, str]]:
    """Resolve user MCP claims with one batched DB load and concurrent tunnels.

    Preserves input server ordering for both resolved targets and per-server
    failure summaries.
    """
    outcomes: list[MCPHttpServerConfig | _StdioMCPTarget | ToolError | None] = [
        None
    ] * len(servers)
    id_entries: list[tuple[int, UserMCPServerClaim, uuid.UUID]] = []

    for idx, server in enumerate(servers):
        if server.id is not None:
            id_entries.append((idx, server, server.id))
            continue
        # Legacy inline claims keep using the single-claim resolution seam.
        try:
            outcomes[idx] = await _resolve_user_mcp_config(server, role)
        except ToolError as e:
            outcomes[idx] = e

    if id_entries:
        integration_ids = list(dict.fromkeys(iid for _, _, iid in id_entries))
        try:
            async with AgentPresetService.with_session(role=role) as svc:
                integrations = await svc.load_mcp_integrations(integration_ids)
                for idx, server, integration_id in id_entries:
                    try:
                        outcomes[idx] = await _resolve_loaded_user_mcp_config(
                            server,
                            integration_id,
                            role,
                            svc=svc,
                            integration=integrations.get(integration_id),
                        )
                    except ToolError as e:
                        outcomes[idx] = e
        except Exception:
            logger.exception(
                "Unexpected error loading MCP integrations for discovery",
                server_names=[server.name for _, server, _ in id_entries],
            )
            for idx, _, integration_id in id_entries:
                if outcomes[idx] is None:
                    outcomes[idx] = ToolError(
                        f"MCP integration {integration_id} could not be resolved"
                    )

    tunneled_entries: list[
        tuple[int, UserMCPServerClaim, uuid.UUID, MCPHttpServerConfig]
    ] = [
        (idx, server, integration_id, outcome)
        for idx, server, integration_id in id_entries
        if isinstance((outcome := outcomes[idx]), dict) and outcome.get("tunnel_id")
    ]
    if tunneled_entries:

        async def _resolve_one_tunnel(
            config: MCPHttpServerConfig,
            server: UserMCPServerClaim,
            integration_id: uuid.UUID,
        ) -> MCPHttpServerConfig | ToolError:
            try:
                return await _attach_user_mcp_tunnel_proxy(
                    config, server, integration_id, role
                )
            except ToolError as e:
                return e

        tunnel_outcomes = await gather_or_cancel(
            *(
                _resolve_one_tunnel(config, server, integration_id)
                for _, server, integration_id, config in tunneled_entries
            )
        )
        for (idx, _, _, _), tunnel_outcome in zip(
            tunneled_entries, tunnel_outcomes, strict=True
        ):
            outcomes[idx] = tunnel_outcome

    resolved_targets: list[MCPHttpServerConfig | _StdioMCPTarget] = []
    failed_servers: dict[str, str] = {}
    for server, outcome in zip(servers, outcomes, strict=True):
        if isinstance(outcome, ToolError):
            failed_servers[server.name] = _safe_user_mcp_error_summary(outcome)
        elif outcome is not None:
            resolved_targets.append(outcome)

    return resolved_targets, failed_servers


async def _session_backend(
    role: Role, session_id: uuid.UUID
) -> AgentBackend[Any, Any] | None:
    """The backend of the session whose turn makes the call, if installed here."""
    async with get_async_session_context_manager() as db:
        backend_id = await db.scalar(
            select(AgentSession.backend_id).where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == role.workspace_id,
            )
        )
    return None if backend_id is None else find_agent_backend(backend_id)


async def _call_stdio_mcp_tool(
    target: _StdioMCPTarget,
    tool_name: str,
    args: dict[str, Any],
    *,
    role: Role,
    session_id: uuid.UUID,
) -> str:
    """Call one tool on a stdio server through the calling session's backend."""
    server = target.server
    if target.active_tool(tool_name) is None:
        # The token allowed it, but the integration has since disabled or
        # lost the tool. Apply the integration's current policy.
        raise ToolError(
            f"Tool '{tool_name}' is not available on MCP server '{server.name}'"
        )
    if (backend := await _session_backend(role, session_id)) is None:
        raise ToolError(
            f"Stdio MCP server '{server.name}' can't be called: "
            "the session's agent backend is unavailable"
        )
    try:
        result = await backend.call_stdio_mcp_tool(server, target.env, tool_name, args)
    except StdioMCPCallUnsupportedError as e:
        raise ToolError(str(e)) from None
    text = flatten_mcp_content_blocks(result.content)
    if result.is_error:
        raise ToolError(text or f"User MCP tool '{tool_name}' failed")
    return text


def _stdio_mcp_tool_definitions(
    target: _StdioMCPTarget,
) -> dict[str, MCPToolDefinition]:
    """List a stdio server's tools from its saved tool list."""
    definitions = (
        stdio_mcp_tool_definition(target.server.name, tool)
        for tool in usable_stdio_mcp_tools(target.tools.values())
    )
    return {definition.name: definition for definition in definitions}


def _build_scoped_tool(
    *,
    tool_name: str,
    description: str,
    parameters_json_schema: dict[str, Any],
    registry_tool: bool = False,
    always_load: bool = False,
    claims: MCPTokenClaims,
) -> TracecatScopedTool:
    schema = (
        build_registry_tool_schema(parameters_json_schema)
        if registry_tool
        else parameters_json_schema
    )
    meta = {ANTHROPIC_ALWAYS_LOAD_META_KEY: True} if always_load else None
    return TracecatScopedTool(
        name=tool_name,
        description=description,
        parameters=schema,
        claims=claims,
        meta=meta,
    )


def _user_mcp_tool_unavailable_reason(
    tool_name: str,
    *,
    claims: MCPTokenClaims,
    failed_servers: dict[str, str],
) -> str:
    parsed = UserMCPClient.parse_user_mcp_tool_name(tool_name)
    if parsed is None:
        return "tool name is not a valid user MCP tool name"

    server_name, _remote_tool_name = parsed
    if error_summary := failed_servers.get(server_name):
        return f"MCP discovery failed for server '{server_name}' ({error_summary})"

    if not any(server.name == server_name for server in claims.user_mcp_servers):
        return f"MCP server '{server_name}' is not present in this token"

    return f"MCP server '{server_name}' did not advertise this tool"


def _build_unavailable_user_mcp_tool(
    tool_name: str,
    *,
    reason: str,
) -> UnavailableUserMCPTool:
    parsed = UserMCPClient.parse_user_mcp_tool_name(tool_name)
    remote_tool_name = parsed[1] if parsed is not None else tool_name
    server_name = parsed[0] if parsed is not None else "unknown"
    error_message = (
        f"User MCP tool '{remote_tool_name}' on server '{server_name}' "
        f"is unavailable: {reason}"
    )
    return UnavailableUserMCPTool(
        name=tool_name,
        description=(
            f"Unavailable user MCP tool. {reason}. Continue without this tool, "
            "or tell the user that the integration is temporarily unavailable."
        ),
        parameters={"type": "object", "additionalProperties": True},
        error_message=error_message,
    )


class _AllowedUserMCPToolDiscovery(NamedTuple):
    definitions: dict[str, MCPToolDefinition]
    failed_servers: dict[str, str]


async def _discover_allowed_user_mcp_tools(
    claims: MCPTokenClaims,
) -> _AllowedUserMCPToolDiscovery:
    allowed_user_tools = _user_mcp_tool_names(claims)
    if not allowed_user_tools or not claims.user_mcp_servers:
        return _AllowedUserMCPToolDiscovery(definitions={}, failed_servers={})

    # Only contact servers that back at least one allowed tool. A configured
    # server whose tools were all disabled or filtered out at compile time
    # must not add latency, retries, or failure noise to this token's listing.
    expected_server_names = {
        parsed[0]
        for tool_name in allowed_user_tools
        if (parsed := UserMCPClient.parse_user_mcp_tool_name(tool_name)) is not None
    }

    role = _set_role_context(claims)
    relevant_servers = [
        server
        for server in claims.user_mcp_servers
        if server.name in expected_server_names
    ]
    resolved_targets, failed_servers = await _resolve_user_mcp_configs(
        relevant_servers, role
    )
    configs: list[MCPHttpServerConfig] = []
    discovered: dict[str, MCPToolDefinition] = {}
    for resolved in resolved_targets:
        if isinstance(resolved, _StdioMCPTarget):
            # Stdio servers are not started to list tools: use the saved list.
            discovered.update(_stdio_mcp_tool_definitions(resolved))
        else:
            configs.append(resolved)

    uncached_configs: list[MCPHttpServerConfig] = []
    for config in configs:
        cached = await _get_cached_user_mcp_discovery(config, role.workspace_id)
        if cached is None:
            uncached_configs.append(config)
        else:
            discovered.update(cached)

    if uncached_configs:
        client = UserMCPClient(uncached_configs)
        discovery = await client.discover_tools_detailed()
        failed_servers.update(discovery.failed_servers)
        discovered.update(discovery.definitions)

        for config in uncached_configs:
            server_name = config["name"]
            if server_name in discovery.failed_servers:
                continue
            await _set_cached_user_mcp_discovery(
                config,
                role.workspace_id,
                _user_mcp_definitions_for_server(discovery.definitions, server_name),
            )

    return _AllowedUserMCPToolDiscovery(
        definitions={
            name: definition
            for name, definition in discovered.items()
            if name in allowed_user_tools
        },
        failed_servers=failed_servers,
    )


class _TokenScopedToolBuild(NamedTuple):
    tools: list[Tool]
    failed_user_mcp_servers: dict[str, str]
    cacheable: bool = True
    hidden_tool_names: frozenset[str] = frozenset()
    """Tools the session may call that are left out of the listing."""


async def _build_token_scoped_tools(claims: MCPTokenClaims) -> _TokenScopedToolBuild:
    """Build the catalog plus per-server discovery failures for cache policy."""
    _set_role_context(claims)
    tools: list[Tool] = []
    registry_tool_count = 0
    internal_tool_count = 0
    user_mcp_tool_count = 0
    always_load_set = frozenset(claims.always_load_actions[:ALWAYS_LOAD_MAX_TOOLS])

    registry_action_names = _registry_action_names(claims)
    registry_coro = (
        fetch_tool_definitions_for_lock(
            registry_action_names,
            claims.registry_lock,
            claims.organization_id,
        )
        if claims.registry_lock is not None
        else fetch_tool_definitions(registry_action_names)
    )
    (
        registry_definitions,
        resource_definitions,
        (user_mcp_definitions, failed_user_mcp_servers),
    ) = await gather_or_cancel(
        registry_coro,
        list_resource_tools(claims),
        _discover_allowed_user_mcp_tools(claims),
    )

    for action_name in registry_action_names:
        if definition := registry_definitions.get(action_name):
            tools.append(
                _build_scoped_tool(
                    tool_name=action_name_to_mcp_tool_name(action_name),
                    description=definition.description,
                    parameters_json_schema=definition.parameters_json_schema,
                    registry_tool=True,
                    always_load=canonical_mcp_tool_name(action_name) in always_load_set,
                    claims=claims,
                )
            )
            registry_tool_count += 1

    plugin_tools = plugin_internal_tools()
    internal_definitions = {
        **get_builder_internal_tool_definitions(),
        **{name: tool.definition for name, tool in plugin_tools.items()},
    }
    internal_tool_names = _internal_tool_names(claims)
    hidden_tool_names: set[str] = set()
    for tool_name in internal_tool_names:
        if definition := internal_definitions.get(tool_name):
            plugin_tool = plugin_tools.get(tool_name)
            if plugin_tool is not None and plugin_tool.hidden:
                hidden_tool_names.add(action_name_to_mcp_tool_name(tool_name))
            tools.append(
                _build_scoped_tool(
                    tool_name=action_name_to_mcp_tool_name(tool_name),
                    description=definition.description,
                    parameters_json_schema=definition.parameters_json_schema,
                    always_load=canonical_mcp_tool_name(tool_name) in always_load_set
                    or (plugin_tool is not None and plugin_tool.always_load),
                    claims=claims,
                )
            )
            internal_tool_count += 1

    tools.extend(
        _build_scoped_tool(
            tool_name=definition.name,
            description=definition.description,
            parameters_json_schema=definition.parameters_json_schema,
            registry_tool=True,
            always_load=canonical_mcp_tool_name(definition.name) in always_load_set,
            claims=claims,
        )
        for definition in resource_definitions
    )

    expected_user_mcp_tool_names = _user_mcp_tool_names(claims)
    if failed_user_mcp_servers:
        logger.warning(
            "Partially failed to discover token-scoped user MCP tools",
            session_id=str(claims.session_id),
            workspace_id=str(claims.workspace_id),
            failed_servers=failed_user_mcp_servers,
        )

    unavailable_user_mcp_tool_names = expected_user_mcp_tool_names - set(
        user_mcp_definitions
    )
    for tool_name in _listed_action_names(claims):
        if definition := user_mcp_definitions.get(tool_name):
            tools.append(
                _build_scoped_tool(
                    tool_name=tool_name,
                    description=definition.description,
                    parameters_json_schema=definition.parameters_json_schema,
                    always_load=canonical_mcp_tool_name(tool_name) in always_load_set,
                    claims=claims,
                )
            )
            user_mcp_tool_count += 1
        elif tool_name in unavailable_user_mcp_tool_names:
            reason = _user_mcp_tool_unavailable_reason(
                tool_name,
                claims=claims,
                failed_servers=failed_user_mcp_servers,
            )
            tools.append(
                _build_unavailable_user_mcp_tool(
                    tool_name,
                    reason=reason,
                )
            )

    logger.info(
        "Built token-scoped MCP tool listing",
        session_id=str(claims.session_id),
        workspace_id=str(claims.workspace_id),
        registry_tool_count=registry_tool_count,
        internal_tool_count=internal_tool_count,
        resource_tool_count=len(resource_definitions),
        user_mcp_tool_count=user_mcp_tool_count,
        unavailable_user_mcp_tool_count=len(unavailable_user_mcp_tool_names),
        failed_server_names=list(failed_user_mcp_servers),
    )

    return _TokenScopedToolBuild(
        tools=tools,
        failed_user_mcp_servers=failed_user_mcp_servers,
        hidden_tool_names=frozenset(hidden_tool_names),
        # Missing registry, internal, resource, or user-MCP definitions must
        # not be pinned in the shared scope cache.
        cacheable=not unavailable_user_mcp_tool_names
        and not failed_user_mcp_servers
        and registry_tool_count == len(registry_action_names)
        and internal_tool_count == len(internal_tool_names)
        and len(resource_definitions) == len(claims.resource_grants),
    )


def _refuse_deferred_action(action_name: str, claims: MCPTokenClaims) -> None:
    """Reject a deferred action: only its minting service may execute it."""
    if action_name not in claims.deferred_actions:
        return
    logger.warning(
        "Deferred MCP action called with a discovery-only token",
        action_name=action_name,
        workspace_id=str(claims.workspace_id),
    )
    raise ToolError(f"Tool '{action_name}' requires approval")


async def _execute_registry_action(
    action_name: str,
    args: dict[str, Any],
    claims: MCPTokenClaims,
    *,
    tool_call_id: str | None = None,
) -> str:
    """Execute one authorized registry action and return JSON text."""
    normalized_action_name = normalize_mcp_tool_name(action_name)
    _refuse_deferred_action(normalized_action_name, claims)
    if normalized_action_name not in claims.allowed_actions:
        logger.warning(
            "Registry action not authorized",
            action_name=normalized_action_name,
            workspace_id=str(claims.workspace_id),
        )
        raise ToolError(f"Tool '{normalized_action_name}' not authorized")

    _set_role_context(claims)
    return await _run_registry_action(
        normalized_action_name, args, claims, tool_call_id=tool_call_id
    )


async def _run_registry_action(
    action_name: str,
    args: dict[str, Any],
    claims: MCPTokenClaims,
    *,
    tool_call_id: str | None,
    granted_by: str | None = None,
) -> str:
    """Run a registry action under the token's lock and return JSON text."""
    tool_name = granted_by or action_name
    try:
        registry_lock = claims.registry_lock
        if registry_lock is None:
            if granted_by is not None:
                # Grants are minted with a lock; a token without one is malformed.
                raise ToolError(f"Tool '{granted_by}' not bound in registry lock")
            # Signed tokens cannot be mutated after issue. Tokens minted before
            # this claim existed get a one-action lock as a rollout fallback.
            async with RegistryLockService.with_session() as lock_service:
                registry_lock = await lock_service.resolve_lock_with_bindings(
                    {action_name}
                )
        elif action_name not in registry_lock.actions:
            # New tokens carry the compile-time scope lock. If that lock does
            # not bind the requested action, fail closed instead of re-resolving.
            raise ToolError(f"Tool '{tool_name}' not bound in registry lock")

        result = await execute_action(
            action_name,
            args,
            claims,
            registry_lock,
            tool_call_id=tool_call_id,
            granted_by=granted_by,
        )
        return json.dumps(result, default=str)
    except (ActionExecutionError, ActionNotAllowedError) as e:
        raise ToolError(str(e)) from e
    except ExecutionError as e:
        error_msg = e.info.message if e.info else str(e)
        logger.warning(
            "Action execution error",
            action_name=action_name,
            workspace_id=str(claims.workspace_id),
            error_type=e.info.type if e.info else "unknown",
            error=error_msg,
        )
        raise ToolError(error_msg) from e
    except EntitlementRequired as e:
        raise ToolError(str(e)) from e
    except BuiltinRegistryHasNoSelectionError as e:
        raise ToolError(str(e)) from e
    except ToolError:
        raise
    except Exception as e:
        if is_cancelled_exception(e):
            # FastMCP treats ordinary exceptions as tool failures. Preserve a
            # remote Temporal cancellation as request cancellation instead.
            raise asyncio.CancelledError() from e
        logger.error(
            "Action execution failed",
            action_name=action_name,
            workspace_id=str(claims.workspace_id),
            error_type=_safe_error_type(e),
        )
    # Raised after the handler so the original is not kept as __context__.
    raise ToolError("Action execution failed")


async def _execute_user_mcp(
    server_name: str,
    tool_name: str,
    args: dict[str, Any],
    claims: MCPTokenClaims,
) -> str:
    """Execute one authorized user MCP tool and return JSON text."""
    scoped_tool_name = f"mcp__{server_name}__{tool_name}"
    _refuse_deferred_action(scoped_tool_name, claims)
    if scoped_tool_name not in claims.allowed_actions:
        logger.warning(
            "User MCP tool not authorized",
            server_name=server_name,
            tool_name=tool_name,
            workspace_id=str(claims.workspace_id),
        )
        raise ToolError(f"Tool '{scoped_tool_name}' not authorized")

    role = _set_role_context(claims)

    ref = next(
        (s for s in claims.user_mcp_servers if s.name == server_name),
        None,
    )
    if ref is None:
        logger.warning(
            "User MCP server not found in claims",
            server_name=server_name,
            workspace_id=str(claims.workspace_id),
        )
        raise ToolError(f"User MCP server '{server_name}' not authorized") from None

    try:
        resolved = await _resolve_user_mcp_config(ref, role, resolve_stdio_env=True)
        if isinstance(resolved, _StdioMCPTarget):
            result = await _call_stdio_mcp_tool(
                resolved, tool_name, args, role=role, session_id=claims.session_id
            )
        else:
            client = UserMCPClient([resolved])
            result = await client.call_tool(server_name, tool_name, args)

        logger.info(
            "User MCP tool executed successfully",
            server_name=server_name,
            tool_name=tool_name,
            workspace_id=str(claims.workspace_id),
        )

        # Flattened text is already a string; dumps would quote-wrap it and
        # double-escape it on the CLI stdout leg.
        if isinstance(result, str):
            return result
        return json.dumps(result, default=str)
    except ToolError:
        raise
    except Exception as e:
        logger.error(
            "User MCP tool execution failed",
            server_name=server_name,
            tool_name=tool_name,
            workspace_id=str(claims.workspace_id),
            error_type=_safe_error_type(e),
        )
        raise ToolError(
            f"User MCP tool '{tool_name}' on server '{server_name}' failed"
        ) from None


async def _execute_internal(
    tool_name: str,
    args: dict[str, Any],
    claims: MCPTokenClaims,
) -> str:
    """Execute one authorized internal tool and return JSON text."""
    _refuse_deferred_action(tool_name, claims)
    _set_role_context(claims)
    if tool_name not in claims.allowed_internal_tools:
        logger.warning(
            "Internal tool not authorized",
            tool_name=tool_name,
            allowed_internal_tools=claims.allowed_internal_tools,
        )
        raise ToolError(f"Tool '{tool_name}' not authorized")

    handler = INTERNAL_TOOL_HANDLERS.get(tool_name) or plugin_internal_tool_handler(
        tool_name
    )
    if not handler:
        logger.warning("Unknown internal tool", tool_name=tool_name)
        raise ToolError(f"Unknown internal tool: {tool_name}")

    try:
        result = await handler(args, claims)
        return json.dumps(result, default=str)

    except InternalToolError as e:
        logger.warning(
            "Internal tool execution error",
            tool_name=tool_name,
            workspace_id=str(claims.workspace_id),
            error_type=_safe_error_type(e),
        )
        raise ToolError(str(e)) from e

    except Exception as e:
        logger.error(
            "Internal tool execution failed",
            tool_name=tool_name,
            workspace_id=str(claims.workspace_id),
            error_type=_safe_error_type(e),
        )
        raise ToolError("Internal tool execution failed") from None


async def call_token_scoped_tool(
    tool_name: str,
    args: dict[str, Any],
    claims: MCPTokenClaims,
) -> str:
    """Run one token-scoped concrete MCP tool call.

    Every tool an agent calls passes through here, so this is where a case
    triage run's calls are recorded.
    """
    if not is_triage_session(claims):
        return await _route_token_scoped_tool(tool_name, args, claims)
    routed_tool_name = strip_tracecat_registry_server_prefix(tool_name)
    if UserMCPClient.parse_user_mcp_tool_name(routed_tool_name) is None:
        routed_tool_name = mcp_tool_name_to_action_name(routed_tool_name)
    return await record_tool_call(
        routed_tool_name,
        strip_proxy_tool_metadata(args),
        claims,
        lambda: _route_token_scoped_tool(tool_name, args, claims),
    )


async def _route_token_scoped_tool(
    tool_name: str,
    args: dict[str, Any],
    claims: MCPTokenClaims,
) -> str:
    """Route one token-scoped concrete MCP tool call."""
    forwarded_args = dict(args)
    routed_tool_name = strip_tracecat_registry_server_prefix(tool_name)
    if parsed := UserMCPClient.parse_user_mcp_tool_name(routed_tool_name):
        server_name, original_tool_name = parsed
        return await _execute_user_mcp(
            server_name,
            original_tool_name,
            forwarded_args,
            claims,
        )

    action_name = mcp_tool_name_to_action_name(routed_tool_name)

    namespace = reserved_tool_namespace(action_name)
    if namespace == ReservedToolNamespace.INTERNAL:
        return await _execute_internal(action_name, forwarded_args, claims)

    tool_call_id = extract_proxy_tool_call_id(forwarded_args)
    if namespace == ReservedToolNamespace.RESOURCE:
        # Loading the resource reads workspace rows, so the role must be set first.
        _set_role_context(claims)
        call = await resolve_resource_tool_call(action_name, forwarded_args, claims)
        return await _run_registry_action(
            call.action,
            call.args,
            claims,
            tool_call_id=tool_call_id,
            granted_by=action_name,
        )
    return await _execute_registry_action(
        action_name,
        forwarded_args,
        claims,
        tool_call_id=tool_call_id,
    )


app = mcp.http_app(path="/mcp")
