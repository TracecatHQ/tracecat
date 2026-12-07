"""Request and response bodies of the internal API the tunnel server calls.

These shapes are a contract with the tunnel server; change both sides together.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tracecat.identifiers import WorkspaceID
from tracecat_ee.tunnels.schemas import TunnelTarget

CSRPem = Annotated[str, StringConstraints(min_length=1, max_length=16384)]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Serial = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{1,40}$")]


class TunnelServerCARead(BaseModel):
    ca_cert_pem: str
    ca_sha256: str


class TunnelServerCertRequest(BaseModel):
    csr_pem: CSRPem
    hosts: list[Annotated[str, StringConstraints(min_length=1, max_length=253)]] = (
        Field(..., min_length=1, max_length=32)
    )


class TunnelServerCertRead(BaseModel):
    cert_pem: str
    ca_cert_pem: str
    not_after: datetime


class TunnelEnrollRequest(BaseModel):
    code: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    csr_pem: CSRPem


class TunnelRenewRequest(BaseModel):
    tunnel_id: uuid.UUID
    serial: Serial
    csr_pem: CSRPem


class TunnelAgentCertRead(BaseModel):
    tunnel_id: uuid.UUID
    cert_pem: str
    ca_cert_pem: str
    not_after: datetime


class TunnelServerPolicyTunnel(BaseModel):
    tunnel_id: uuid.UUID
    workspace_id: WorkspaceID
    enabled: bool
    allowed_targets: list[TunnelTarget]
    cert_serials: list[str] = Field(
        description="The agent's current and previous certificate serials."
    )


class TunnelServerPolicyRead(BaseModel):
    tunnels: list[TunnelServerPolicyTunnel]


class TunnelServerAgentStatus(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tunnel_id: uuid.UUID
    connected_at: datetime | None = None
    remote_addr: str | None = Field(default=None, max_length=255)
    agent_version: str | None = Field(default=None, max_length=64)


class TunnelServerStatusReport(BaseModel):
    """The agents connected to the tunnel server right now."""

    model_config = ConfigDict(extra="ignore")

    server_version: str | None = Field(default=None, max_length=64)
    install_sh_sha256: Sha256Hex | None = None
    agents: list[TunnelServerAgentStatus] = Field(default_factory=list)
