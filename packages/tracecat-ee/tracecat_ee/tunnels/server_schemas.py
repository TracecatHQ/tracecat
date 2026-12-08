"""Request and response bodies of the internal API the tunnel server calls.

These shapes are a contract with the tunnel server; change both sides together.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints

from tracecat.identifiers import WorkspaceID
from tracecat_ee.tunnels.schemas import TunnelHost, TunnelTarget

CSRPem = Annotated[str, StringConstraints(min_length=1, max_length=16384)]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Serial = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{1,40}$")]

MAX_REPORTED_AGENTS = 100_000
"""Upper bound on agents in one status report, far above any real installation."""


def _truncate(limit: int):
    def truncate(value: Any) -> Any:
        return value[:limit] if isinstance(value, str) else value

    return BeforeValidator(truncate)


# Agents supply these values, so an odd one must not fail the whole report.
ReportedText = Annotated[str | None, _truncate(255)]
ReportedVersion = Annotated[str | None, _truncate(64)]


class TunnelServerError(StrEnum):
    """``detail`` values of the internal API's error responses."""

    INVALID_CODE = "invalid_code"
    """403 from ``/enroll``: unknown, used or expired code, or a disabled tunnel."""
    REVOKED = "revoked"
    """403 from ``/renew``: not the current or previous serial, or a disabled tunnel."""
    INVALID_CSR = "invalid_csr"
    """400: the CSR is malformed or does not use an ECDSA P-256 key."""


class TunnelServerCARead(BaseModel):
    ca_cert_pem: str
    ca_sha256: str


class TunnelServerCertRequest(BaseModel):
    csr_pem: CSRPem
    hosts: list[TunnelHost] = Field(..., min_length=1, max_length=32)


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
    remote_addr: ReportedText = None
    agent_version: ReportedVersion = None


class TunnelServerStatusReport(BaseModel):
    """The agents connected to the tunnel server right now.

    The API stores only which tunnels are connected and the install script
    hash; the other fields are accepted for the contract and for logs.
    """

    model_config = ConfigDict(extra="ignore")

    server_version: ReportedVersion = None
    install_sh_sha256: Sha256Hex | None = None
    agents: list[TunnelServerAgentStatus] = Field(
        default_factory=list, max_length=MAX_REPORTED_AGENTS
    )
