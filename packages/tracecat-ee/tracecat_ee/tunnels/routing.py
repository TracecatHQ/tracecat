"""Route one action's HTTP(S) traffic through its tunnel's gateway."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import uuid
from dataclasses import dataclass, field
from urllib.parse import quote

from sqlalchemy import select

from tracecat import config
from tracecat.auth.secrets import get_db_encryption_key, get_service_key
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import WorkspaceTunnel
from tracecat.dsl.enums import PlatformAction
from tracecat.dsl.schemas import RunActionInput
from tracecat.exceptions import TracecatException
from tracecat.identifiers import OrganizationID, WorkspaceID
from tracecat.secrets.encryption import decrypt_value
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat_ee.tunnels.gateways import (
    TUNNELS_REQUIRE_KUBERNETES,
    TUNNELS_REQUIRE_SERVER,
    TUNNELS_UNAVAILABLE,
)
from tracecat_ee.tunnels.k8s import TunnelGatewayBackend, gateway_backend
from tracecat_ee.tunnels.schemas import TunnelProvider
from tracecat_ee.tunnels.tokens import (
    TUNNEL_TOKEN_MAX_TTL_SECONDS,
    derive_proxy_token_key,
    mint_tunnel_token,
)

PROXY_USERNAME = "tracecat"


class TunnelRouteError(TracecatException):
    """The action's tunnel cannot be used. The action must not run."""


def effective_tunnel(input: RunActionInput) -> str | None:
    """The action's tunnel, falling back to the workflow default.

    The workflow default skips platform actions such as subflows, loops,
    agents, and Python scripts; they cannot be routed through a tunnel.
    """
    if input.task.tunnel:
        return input.task.tunnel
    if PlatformAction.is_interface(input.task.action):
        return None
    return input.run_context.tunnel


@dataclass(frozen=True)
class TunnelRoute:
    """Where a tunneled action sends traffic, and how it authenticates."""

    tunnel_id: uuid.UUID
    tunnel_name: str
    gateway_ip: str
    gateway_port: int
    proxy_url: str = field(repr=False)


@dataclass(frozen=True)
class TunnelTarget:
    """A tunnel that passed its checks, ready to mint proxy tokens for.

    Holds the token signing key, so one lookup can serve several actions that
    each mint their own short-lived token. That is the tunnel's own gateway key
    for Pangolin tunnels, and the key derived from the service key for native
    tunnels.
    """

    tunnel_id: uuid.UUID
    tunnel_name: str
    workspace_id: WorkspaceID
    gateway_ip: str
    gateway_port: int
    gateway_key: str | bytes = field(repr=False)
    native: bool = False


def gateway_host(tunnel_id: uuid.UUID) -> str:
    return config.TRACECAT__TUNNEL_GATEWAY_HOST_TEMPLATE.format(tunnel_id=tunnel_id)


async def _resolve_gateway_ip(host: str, port: int) -> str:
    """Resolve the gateway once so the sandbox can be locked to one address."""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(
            host, port, family=socket.AF_INET, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        raise TunnelRouteError(f"Tunnel gateway {host} is unreachable") from exc
    if not infos:
        raise TunnelRouteError(f"Tunnel gateway {host} is unreachable")
    return str(infos[0][4][0])


async def resolve_tunnel_route(
    *,
    workspace_id: WorkspaceID,
    organization_id: OrganizationID,
    subject: str,
    name: str | None = None,
    tunnel_id: uuid.UUID | None = None,
    action_ref: str | None = None,
    ttl_seconds: int = TUNNEL_TOKEN_MAX_TTL_SECONDS,
) -> TunnelRoute:
    """Check the tunnel can be used now and mint a proxy token for it.

    Look the tunnel up by exactly one of ``name`` or ``tunnel_id``. Errors
    never fall back to direct egress.
    """
    target = await resolve_tunnel_target(
        workspace_id=workspace_id,
        organization_id=organization_id,
        name=name,
        tunnel_id=tunnel_id,
    )
    return mint_tunnel_route(
        target, subject=subject, action_ref=action_ref, ttl_seconds=ttl_seconds
    )


async def resolve_tunnel_target(
    *,
    workspace_id: WorkspaceID,
    organization_id: OrganizationID,
    name: str | None = None,
    tunnel_id: uuid.UUID | None = None,
) -> TunnelTarget:
    """Check the tunnel can be used now and resolve its gateway.

    Look the tunnel up by exactly one of ``name`` or ``tunnel_id``. The lookup
    is filtered by workspace explicitly; callers such as the executor have no
    workspace role for RLS. Errors never fall back to direct egress.
    """
    if (name is None) == (tunnel_id is None):
        raise ValueError("Pass exactly one of name or tunnel_id")
    backend = gateway_backend()
    if backend is TunnelGatewayBackend.NONE:
        raise TunnelRouteError(TUNNELS_UNAVAILABLE)
    async with get_async_session_bypass_rls_context_manager() as session:
        if not await is_org_entitled(session, organization_id, Entitlement.TUNNELS):
            raise TunnelRouteError("Tunnels are not available on your current plan")
        stmt = select(WorkspaceTunnel).where(
            WorkspaceTunnel.workspace_id == workspace_id
        )
        if tunnel_id is not None:
            stmt = stmt.where(WorkspaceTunnel.id == tunnel_id)
        else:
            stmt = stmt.where(WorkspaceTunnel.name == name)
        tunnel = (await session.execute(stmt)).scalar_one_or_none()
        if tunnel is None:
            raise TunnelRouteError(
                f"Tunnel {name!r} not found in this workspace. Create it, or "
                "remove it from the workflow or agent that uses it."
                if name is not None
                else "Tunnel not found in this workspace"
            )
        name = tunnel.name
        if not tunnel.enabled:
            raise TunnelRouteError(f"Tunnel {name!r} is disabled")
        tunnel_id = tunnel.id
        native = tunnel.provider == TunnelProvider.NATIVE.value
        gateway_key: str | bytes
        if native:
            # Every native tunnel goes through the one tunnel server.
            if backend is not TunnelGatewayBackend.SERVER:
                raise TunnelRouteError(TUNNELS_REQUIRE_SERVER)
            gateway_key = derive_proxy_token_key(get_service_key())
        else:
            if backend is not TunnelGatewayBackend.KUBERNETES:
                raise TunnelRouteError(TUNNELS_REQUIRE_KUBERNETES)
            if tunnel.encrypted_gateway_key is None:
                raise TunnelRouteError(f"Tunnel {name!r} has no gateway key")
            gateway_key = decrypt_value(
                tunnel.encrypted_gateway_key, key=get_db_encryption_key()
            ).decode("utf-8")

    port = config.TRACECAT__TUNNEL_GATEWAY_PORT
    ip = await _resolve_gateway_ip(gateway_host(tunnel_id), port)
    return TunnelTarget(
        tunnel_id=tunnel_id,
        tunnel_name=name,
        workspace_id=workspace_id,
        gateway_ip=ip,
        gateway_port=port,
        gateway_key=gateway_key,
        native=native,
    )


def mint_tunnel_route(
    target: TunnelTarget,
    *,
    subject: str,
    action_ref: str | None = None,
    ttl_seconds: int = TUNNEL_TOKEN_MAX_TTL_SECONDS,
) -> TunnelRoute:
    """Mint a fresh proxy token for one action through a resolved tunnel."""
    token = mint_tunnel_token(
        gateway_key=target.gateway_key,
        tunnel_id=target.tunnel_id,
        workspace_id=target.workspace_id,
        subject=subject,
        action_ref=action_ref,
        ttl_seconds=ttl_seconds,
        legacy_claims=not target.native,
    )
    ip, port = target.gateway_ip, target.gateway_port
    return TunnelRoute(
        tunnel_id=target.tunnel_id,
        tunnel_name=target.tunnel_name,
        gateway_ip=ip,
        gateway_port=port,
        proxy_url=f"http://{PROXY_USERNAME}:{quote(token, safe='')}@{ip}:{port}",
    )


def tunnel_proxy_env(proxy_url: str) -> dict[str, str]:
    """Environment that sends every HTTP(S) client in the action through the gateway."""
    return {
        "HTTP_PROXY": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "ALL_PROXY": proxy_url,
        "http_proxy": proxy_url,
        "https_proxy": proxy_url,
        "all_proxy": proxy_url,
        "NO_PROXY": "",
        "no_proxy": "",
        "TRACECAT__TUNNEL_PROXY_URL": proxy_url,
    }
