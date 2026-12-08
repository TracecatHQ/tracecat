"""Keep tunnel gateways in step with tunnels for the configured backend."""

from __future__ import annotations

import asyncio
import uuid

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.db.engine import (
    get_async_engine,
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.locks import hold_pg_advisory_xact_lock
from tracecat.db.models import Workspace, WorkspaceTunnel
from tracecat.exceptions import TracecatValidationError
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger
from tracecat.secrets.encryption import decrypt_value
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat_ee.tunnels.k8s import (
    GatewaySpec,
    KubernetesClient,
    KubernetesError,
    KubernetesGateways,
    TunnelGatewayBackend,
    gateway_backend,
    reconcile_forever,
)
from tracecat_ee.tunnels.schemas import TunnelHost, TunnelProvider

# Arbitrary constant that identifies the gateway reconcile leader lock.
_RECONCILE_LOCK_KEY = 0x7472_6163_7475_6E6C


_PUBLIC_HOST = TypeAdapter(TunnelHost)


class TunnelGatewayUnavailableError(TracecatValidationError):
    """This deployment cannot serve the tunnel's provider."""


_PROVIDER_REQUIREMENTS: dict[TunnelProvider, str] = {
    TunnelProvider.PANGOLIN: (
        "Pangolin tunnels require Tracecat on Kubernetes with tunnel gateways "
        "enabled (TRACECAT__TUNNEL_GATEWAY_BACKEND=kubernetes)"
    ),
    TunnelProvider.NATIVE: (
        "Native tunnels require the tunnel server "
        "(TRACECAT__TUNNEL_GATEWAY_BACKEND=server)"
    ),
}
NO_GATEWAY_BACKEND = (
    "Tunnels require a tunnel gateway backend: set TRACECAT__TUNNEL_GATEWAY_BACKEND "
    "to server (tunnel server) or kubernetes (Pangolin gateways)"
)
NATIVE_REQUIRES_PUBLIC_HOST = (
    "Native tunnels require TRACECAT__TUNNEL_PUBLIC_HOST, the host site agents dial"
)
TUNNEL_SERVER_KEY_MIN_LENGTH = 32
NATIVE_REQUIRES_SERVER_KEY = (
    "Native tunnels require TRACECAT__TUNNEL_SERVER_KEY, a secret of at least "
    f"{TUNNEL_SERVER_KEY_MIN_LENGTH} characters shared with the tunnel server"
)


def deployment_provider() -> TunnelProvider | None:
    """The tunnel provider this deployment serves, from its gateway backend.

    Each provider has exactly one backend: Pangolin tunnels need per-tunnel
    gateways on Kubernetes, and native tunnels need the shared tunnel server.
    """
    match gateway_backend():
        case TunnelGatewayBackend.KUBERNETES:
            return TunnelProvider.PANGOLIN
        case TunnelGatewayBackend.SERVER:
            return TunnelProvider.NATIVE
        case TunnelGatewayBackend.NONE:
            return None


def provider_requirement(provider: TunnelProvider) -> str:
    """What a deployment needs to serve ``provider``, for error messages."""
    return _PROVIDER_REQUIREMENTS[provider]


def public_host() -> str | None:
    """``TRACECAT__TUNNEL_PUBLIC_HOST``, normalized like a tunnel target host.

    ``None`` when unset. Raises ``ValueError`` when it is not a hostname or IP
    address.
    """
    if not (raw := config.TRACECAT__TUNNEL_PUBLIC_HOST):
        return None
    return _PUBLIC_HOST.validate_python(raw)


def require_public_host() -> str:
    """The normalized public host, or ``TunnelGatewayUnavailableError`` if unset."""
    if (host := public_host()) is None:
        raise TunnelGatewayUnavailableError(NATIVE_REQUIRES_PUBLIC_HOST)
    return host


def tunnel_server_key() -> str | None:
    """``TRACECAT__TUNNEL_SERVER_KEY``, or ``None`` if unset or too short."""
    key = config.TRACECAT__TUNNEL_SERVER_KEY
    return key if len(key) >= TUNNEL_SERVER_KEY_MIN_LENGTH else None


def require_provider(provider: TunnelProvider) -> None:
    """Raise unless this deployment can manage tunnels of ``provider``.

    Managing native tunnels also needs the public host, which install commands
    and the tunnel server's certificate name.
    """
    if deployment_provider() is not provider:
        raise TunnelGatewayUnavailableError(provider_requirement(provider))
    if provider is TunnelProvider.NATIVE:
        require_public_host()


def kubernetes_enabled() -> bool:
    return gateway_backend() is TunnelGatewayBackend.KUBERNETES


def validate_gateway_config() -> None:
    """Fail at startup on tunnel settings that can't work.

    The API, executor, agent-executor and agent-worker call this at startup.
    Each fails on an unknown ``TRACECAT__TUNNEL_GATEWAY_BACKEND`` and, with the
    ``server`` backend, on a host template containing ``{tunnel_id}``: one
    tunnel server serves every native tunnel. With the ``server`` backend, each
    also requires ``TRACECAT__TUNNEL_SERVER_KEY``: the API checks the tunnel
    server's requests with it, and the others sign proxy tokens with a key
    derived from it. Each also rejects an invalid
    ``TRACECAT__TUNNEL_PUBLIC_HOST`` when set; in practice only the API checks
    it, because Compose and Helm pass the public host only to the API.
    """
    if gateway_backend() is not TunnelGatewayBackend.SERVER:
        return
    if "{tunnel_id}" in config.TRACECAT__TUNNEL_GATEWAY_HOST_TEMPLATE:
        raise ValueError(
            "TRACECAT__TUNNEL_GATEWAY_HOST_TEMPLATE must be the tunnel server's "
            "host, without {tunnel_id}, when TRACECAT__TUNNEL_GATEWAY_BACKEND=server"
        )
    if tunnel_server_key() is None:
        raise ValueError(NATIVE_REQUIRES_SERVER_KEY)
    try:
        public_host()
    except ValidationError as exc:
        raise ValueError(
            "TRACECAT__TUNNEL_PUBLIC_HOST must be a hostname or IP address"
        ) from exc


def gateway_host(provider: TunnelProvider, tunnel_id: uuid.UUID) -> str:
    """The host executors send a tunnel's traffic to."""
    template = config.TRACECAT__TUNNEL_GATEWAY_HOST_TEMPLATE
    match provider:
        case TunnelProvider.NATIVE:
            return template  # The one tunnel server.
        case TunnelProvider.PANGOLIN:
            return template.format(tunnel_id=tunnel_id)  # The tunnel's own gateway.


def _decrypt(value: bytes) -> str:
    return decrypt_value(value, key=get_db_encryption_key()).decode("utf-8")


def gateway_spec(
    tunnel: WorkspaceTunnel, *, entitled: bool = True
) -> GatewaySpec | None:
    """Return the gateway spec for a tunnel, or ``None`` if it has no gateway.

    Only Pangolin tunnels with a gateway key have one; native tunnels use the
    shared tunnel server.
    """
    if (
        tunnel.encrypted_gateway_key is None
        or tunnel.endpoint is None
        or tunnel.client_id is None
        or tunnel.encrypted_client_secret is None
    ):
        return None
    return GatewaySpec(
        tunnel_id=tunnel.id,
        endpoint=tunnel.endpoint,
        client_id=tunnel.client_id,
        client_secret=_decrypt(tunnel.encrypted_client_secret),
        gateway_key=_decrypt(tunnel.encrypted_gateway_key),
        enabled=tunnel.enabled and entitled,
    )


async def sync_gateway(tunnel: WorkspaceTunnel) -> None:
    """Apply a tunnel's gateway objects. Failures are left to the reconciler."""
    if not kubernetes_enabled():
        return
    spec = gateway_spec(tunnel)
    try:
        async with KubernetesClient() as client:
            gateways = KubernetesGateways(client)
            if spec is None:
                await gateways.delete(tunnel.id)
            else:
                await gateways.apply(spec)
    except (KubernetesError, OSError) as exc:
        logger.warning(
            "Failed to sync tunnel gateway; the reconciler will retry",
            tunnel_id=str(tunnel.id),
            error=str(exc),
        )


async def delete_gateway(tunnel_id: uuid.UUID) -> None:
    """Delete a tunnel's gateway objects. Failures are left to the reconciler."""
    if not kubernetes_enabled():
        return
    try:
        async with KubernetesClient() as client:
            await KubernetesGateways(client).delete(tunnel_id)
    except (KubernetesError, OSError) as exc:
        logger.warning(
            "Failed to delete tunnel gateway; the reconciler will retry",
            tunnel_id=str(tunnel_id),
            error=str(exc),
        )


async def gateway_ready(tunnel_id: uuid.UUID) -> bool | None:
    """Whether the tunnel's gateway is ready; ``None`` if Tracecat does not run it."""
    if not kubernetes_enabled():
        return None
    try:
        async with KubernetesClient() as client:
            return await KubernetesGateways(client).ready(tunnel_id)
    except (KubernetesError, OSError) as exc:
        logger.warning(
            "Failed to read tunnel gateway status",
            tunnel_id=str(tunnel_id),
            error=str(exc),
        )
        return None


async def desired_gateway_specs(session: AsyncSession) -> list[GatewaySpec]:
    """Every tunnel with a gateway key, scaled to zero when disabled or unentitled."""
    result = await session.execute(
        select(WorkspaceTunnel, Workspace.organization_id).join(
            Workspace, Workspace.id == WorkspaceTunnel.workspace_id
        )
    )
    entitled: dict[OrganizationID, bool] = {}
    specs: list[GatewaySpec] = []
    for tunnel, organization_id in result.tuples().all():
        if organization_id not in entitled:
            entitled[organization_id] = await is_org_entitled(
                session, organization_id, Entitlement.TUNNELS
            )
        if spec := gateway_spec(tunnel, entitled=entitled[organization_id]):
            specs.append(spec)
    return specs


async def reconcile_gateways_once() -> None:
    """Reconcile gateway objects if this process holds the leader lock."""
    # The lock spans the Kubernetes calls, so it lives on its own connection.
    async with hold_pg_advisory_xact_lock(
        get_async_engine(), _RECONCILE_LOCK_KEY, wait=False
    ) as holder:
        if holder is None:
            return
        async with get_async_session_bypass_rls_context_manager() as session:
            specs = await desired_gateway_specs(session)
        async with KubernetesClient() as client:
            applied, deleted = await KubernetesGateways(client).reconcile(specs)
        if deleted:
            logger.info("Reconciled tunnel gateways", applied=applied, deleted=deleted)


async def start_tunnel_gateway_reconciler(
    stop_event: asyncio.Event | None = None,
) -> None:
    """Run the gateway reconcile loop until stopped."""
    await reconcile_forever(
        reconcile_gateways_once,
        interval=config.TRACECAT__TUNNEL_GATEWAY_RECONCILE_INTERVAL,
        stop_event=stop_event,
    )
