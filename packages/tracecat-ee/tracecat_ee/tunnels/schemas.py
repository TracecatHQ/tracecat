"""Schemas for workspace network tunnels."""

from __future__ import annotations

import ipaddress
import re
import socket
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from tracecat.db.models import WorkspaceTunnel
from tracecat.identifiers import WorkspaceID

TunnelName = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z0-9]([a-z0-9_-]*[a-z0-9])?$", min_length=1, max_length=63
    ),
]
"""Workspace-unique tunnel name used to reference the tunnel, e.g. 'onprem-splunk'."""

TunnelPort = Annotated[int, Field(ge=1, le=65535)]

_HOSTNAME_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def _normalize_host(value: str) -> str:
    """Lowercase a hostname or IP address and drop a trailing dot."""
    host = value.strip().lower().rstrip(".")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not host or not all(_HOSTNAME_LABEL.fullmatch(p) for p in host.split(".")):
        raise ValueError("host must be an exact hostname or IP address")
    return host


TunnelHost = Annotated[
    str, Field(min_length=1, max_length=253), AfterValidator(_normalize_host)
]
"""An exact hostname or IP address, normalized. Wildcards and CIDR ranges are rejected."""


class TunnelProvider(StrEnum):
    PANGOLIN = "pangolin"
    NATIVE = "native"
    """A site agent dials Tracecat's tunnel server; no third-party service."""


class TunnelTarget(BaseModel):
    """A single private host and the TCP ports actions may reach through the tunnel."""

    model_config = ConfigDict(extra="forbid")

    host: TunnelHost = Field(
        ...,
        description="Exact hostname or IP address. Wildcards and CIDR ranges are not allowed.",
    )
    ports: list[TunnelPort] = Field(..., min_length=1, max_length=64)

    @field_validator("ports")
    @classmethod
    def validate_ports(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("ports must be unique")
        return sorted(value)


def _validate_endpoint(value: AnyHttpUrl) -> str:
    if value.scheme != "https":
        raise ValueError("endpoint must use https")
    if value.username or value.password:
        raise ValueError("endpoint must not contain credentials")
    if value.query or value.fragment:
        raise ValueError("endpoint must not contain a query or fragment")
    return str(value).rstrip("/")


def _validate_targets(targets: list[TunnelTarget]) -> list[TunnelTarget]:
    hosts = [target.host for target in targets]
    if len(set(hosts)) != len(hosts):
        raise ValueError("allowed_targets must not repeat a host")
    _reject_internal_hosts(targets)
    return targets


def _target_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address ``host`` names, including numeric IPv4 forms such as
    ``127.1``, ``2130706433``, ``0x7f000001`` or ``0177.0.0.1``.

    ``ipaddress`` rejects those forms, so they pass as hostnames, but many
    resolvers read them as IPv4 addresses.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def _is_internal_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    if (address := _target_address(host)) is None:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return (
        address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
    )


def _reject_internal_hosts(targets: list[TunnelTarget] | None) -> None:
    """Reject loopback, link-local, and metadata targets on create and update.

    Gateways also refuse these at dial time, after DNS resolution.
    """
    for target in targets or ():
        if _is_internal_host(target.host):
            raise ValueError(
                f"{target.host} is a loopback, link-local, or metadata address"
            )


class TunnelCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: TunnelName
    description: str | None = Field(default=None, max_length=1000)
    provider: Literal[TunnelProvider.PANGOLIN] = TunnelProvider.PANGOLIN
    endpoint: AnyHttpUrl = Field(
        ...,
        description="Base URL of the Pangolin server, either Pangolin Cloud or self-hosted.",
    )
    client_id: str = Field(..., min_length=1, max_length=255)
    client_secret: SecretStr = Field(..., min_length=1, max_length=1024)
    allowed_targets: list[TunnelTarget] = Field(..., min_length=1, max_length=100)
    enabled: bool = True

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: AnyHttpUrl) -> AnyHttpUrl:
        _validate_endpoint(value)
        return value

    @field_validator("allowed_targets")
    @classmethod
    def validate_allowed_targets(cls, value: list[TunnelTarget]) -> list[TunnelTarget]:
        return _validate_targets(value)


class TunnelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: TunnelName | None = None
    description: str | None = Field(default=None, max_length=1000)
    endpoint: AnyHttpUrl | None = None
    client_id: str | None = Field(default=None, min_length=1, max_length=255)
    client_secret: SecretStr | None = Field(default=None, min_length=1, max_length=1024)
    allowed_targets: list[TunnelTarget] | None = Field(
        default=None, min_length=1, max_length=100
    )
    enabled: bool | None = None

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if value is not None:
            _validate_endpoint(value)
        return value

    @field_validator("allowed_targets")
    @classmethod
    def validate_allowed_targets(
        cls, value: list[TunnelTarget] | None
    ) -> list[TunnelTarget] | None:
        return _validate_targets(value) if value is not None else None

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> Self:
        for field in (
            "name",
            "endpoint",
            "client_id",
            "client_secret",
            "allowed_targets",
            "enabled",
        ):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(
                    f"{field} cannot be null; omit the field to leave it unchanged"
                )
        return self


class TunnelRead(BaseModel):
    """Tunnel metadata. The client secret is write-only and never returned."""

    id: uuid.UUID
    workspace_id: WorkspaceID
    name: str
    description: str | None
    provider: TunnelProvider
    endpoint: str | None = Field(
        description="Pangolin server URL. Native tunnels have none."
    )
    client_id: str | None = Field(
        description="Pangolin machine client ID. Native tunnels have none."
    )
    allowed_targets: list[TunnelTarget]
    enabled: bool
    has_gateway_key: bool
    managed: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_database(cls, obj: WorkspaceTunnel) -> TunnelRead:
        return cls(
            id=obj.id,
            workspace_id=obj.workspace_id,
            name=obj.name,
            description=obj.description,
            provider=tunnel_provider(obj),
            endpoint=obj.endpoint,
            client_id=obj.client_id,
            allowed_targets=deserialize_targets(obj.allowed_targets),
            enabled=obj.enabled,
            has_gateway_key=obj.encrypted_gateway_key is not None,
            managed=obj.managed,
            created_at=obj.created_at,
            updated_at=obj.updated_at,
        )


class TunnelDetailRead(TunnelRead):
    """A tunnel and the resources that reference it."""

    referenced_by: list[TunnelReference] = Field(
        description=(
            "MCP integrations, current agent preset versions and workflows that "
            "route through the tunnel. Each kind is capped at 200 entries."
        )
    )


class TunnelAvailabilityRead(BaseModel):
    """Whether this deployment can run tunnel gateways."""

    available: bool = Field(
        ...,
        description=(
            "False when Tracecat runs without a tunnel gateway backend, or with "
            "the tunnel server backend but no `TRACECAT__TUNNEL_PUBLIC_HOST`."
        ),
    )
    provider: TunnelProvider | None = Field(
        default=None,
        description=(
            "Provider of tunnels created here: `pangolin` with the Kubernetes "
            "gateway backend, `native` with the tunnel server backend."
        ),
    )
    reason: str | None = Field(
        default=None,
        description="Why tunnels can't be created here, naming the setting to change.",
    )


class TunnelGatewayKeyRead(BaseModel):
    """A newly issued gateway key. It is only returned once, at issue time."""

    tunnel_id: uuid.UUID
    gateway_key: str = Field(
        ...,
        description="Configure this on the tunnel gateway. Issuing a new key revokes the old one.",
    )


class TunnelGatewayPolicyRead(BaseModel):
    """What a running gateway may currently do. Fetched with its gateway key."""

    tunnel_id: uuid.UUID
    workspace_id: WorkspaceID
    allowed_targets: list[TunnelTarget]
    managed: bool


class _SiteTunnelCreate(BaseModel):
    """A tunnel whose site connection Tracecat sets up: just a name and targets."""

    model_config = ConfigDict(extra="forbid")

    name: TunnelName
    description: str | None = Field(default=None, max_length=1000)
    allowed_targets: list[TunnelTarget] = Field(..., min_length=1, max_length=100)

    @field_validator("allowed_targets")
    @classmethod
    def validate_allowed_targets(cls, value: list[TunnelTarget]) -> list[TunnelTarget]:
        return _validate_targets(value)


class ManagedTunnelCreate(_SiteTunnelCreate):
    """Create a tunnel whose Pangolin site, machine client, and resources Tracecat manages."""


class NativeTunnelCreate(_SiteTunnelCreate):
    """Create a native tunnel. A site agent connects it to Tracecat's tunnel server."""


class NativeTunnelEnrollment(BaseModel):
    """A one-time enrollment code and the commands that install a site agent with it.

    Only returned once, when the code is issued. Only a hash of the code is stored.
    """

    tunnel_id: uuid.UUID
    enroll_code: str
    enroll_code_expires_at: datetime
    server: str = Field(description="Tunnel server address agents dial, host:port.")
    ca_sha256: str = Field(
        description="SHA-256 of the tunnel CA certificate. Agents pin the CA by it."
    )
    docker_install_command: str | None = Field(
        description="None when no agent image is configured."
    )
    kubernetes_install_command: str | None = Field(
        description=(
            "kubectl apply with the agent's manifest, for the current namespace. "
            "None when no agent image is configured."
        )
    )
    linux_install_command: str | None = Field(
        description="None until the tunnel server has reported its install script hash."
    )


class NativeTunnelCreated(BaseModel):
    """A new native tunnel and its one-time enrollment."""

    tunnel: TunnelRead
    enrollment: NativeTunnelEnrollment


class ManagedTunnelCreated(BaseModel):
    """A new managed tunnel. The site credentials are only returned once."""

    tunnel: TunnelRead
    site_id: str
    site_secret: str
    site_endpoint: str
    site_install_command: str


class TunnelStatusRead(BaseModel):
    tunnel_id: uuid.UUID
    managed: bool
    site_online: bool | None
    gateway_ready: bool | None = None
    """Whether the Tracecat-run gateway has a ready pod. ``None`` when gateways
    are run outside Tracecat or the gateway has not been created yet."""


def serialize_targets(targets: list[TunnelTarget]) -> list[dict[str, Any]]:
    return [target.model_dump(mode="json") for target in targets]


def deserialize_targets(raw: list[dict[str, Any]]) -> list[TunnelTarget]:
    return [TunnelTarget.model_validate(target) for target in raw]


def tunnel_provider(tunnel: WorkspaceTunnel) -> TunnelProvider:
    return TunnelProvider(tunnel.provider)


def serialize_endpoint(endpoint: AnyHttpUrl) -> str:
    return _validate_endpoint(endpoint)


class TunnelReferenceKind(StrEnum):
    MCP_INTEGRATION = "mcp_integration"
    AGENT_PRESET = "agent_preset"
    WORKFLOW = "workflow"

    @property
    def by_name(self) -> bool:
        """Whether the resource stores the tunnel name rather than its ID."""
        return self is not TunnelReferenceKind.MCP_INTEGRATION

    @property
    def read_scope(self) -> str:
        """The scope a caller needs to see this kind of resource."""
        match self:
            case TunnelReferenceKind.MCP_INTEGRATION:
                return "integration:read"
            case TunnelReferenceKind.AGENT_PRESET:
                return "agent:read"
            case TunnelReferenceKind.WORKFLOW:
                return "workflow:read"


class TunnelReference(BaseModel):
    """A workspace resource that routes traffic through a tunnel."""

    kind: TunnelReferenceKind
    id: uuid.UUID
    name: str
    detail: str | None = Field(
        default=None,
        description="Where in the resource the tunnel is set, e.g. an action or tool",
    )
