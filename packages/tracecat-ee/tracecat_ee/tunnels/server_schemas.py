"""Request and response bodies of the internal API the tunnel server calls.

These shapes are a contract with the tunnel server; change both sides together.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tracecat.identifiers import WorkspaceID
from tracecat_ee.tunnels.schemas import TunnelHost, TunnelTarget

CSRPem = Annotated[str, StringConstraints(min_length=1, max_length=16384)]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Serial = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{1,40}$")]

MAX_REPORTED_AGENTS = 100_000
"""Upper bound on agents in one status report, far above any real installation."""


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
    ca_sha256: Sha256Hex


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
    cert_serials: list[Serial] = Field(
        description="The agent's current and previous certificate serials."
    )


class TunnelServerPolicyRead(BaseModel):
    tunnels: list[TunnelServerPolicyTunnel]


class TunnelServerAgentStatus(BaseModel):
    """One connected agent. The API reads only its tunnel ID."""

    model_config = ConfigDict(extra="ignore")

    tunnel_id: uuid.UUID


class TunnelServerStatusReport(BaseModel):
    """The agents connected to the tunnel server right now.

    The API reads only the connected tunnel IDs and the install script hash.
    The contract's other fields (versions, addresses, connection times) are
    accepted and ignored, so an odd value from one agent can't fail the report.
    """

    model_config = ConfigDict(extra="ignore")

    install_sh_sha256: Sha256Hex | None = None
    agents: list[TunnelServerAgentStatus] = Field(
        default_factory=list, max_length=MAX_REPORTED_AGENTS
    )
