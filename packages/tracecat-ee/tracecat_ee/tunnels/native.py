"""Native tunnels: enrollment, certificates, policy and site status.

A native tunnel needs no third-party service. A site agent enrolls once with a
one-time code, receives a client certificate signed by the installation's
tunnel CA, and keeps one TLS connection open to the tunnel server. The tunnel
server calls the internal API backed by this module; it stores nothing itself.
"""

from __future__ import annotations

import hashlib
import ipaddress
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography import x509
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.db.models import (
    TunnelCA,
    TunnelServerStatus,
    Workspace,
    WorkspaceTunnel,
    WorkspaceTunnelAgent,
)
from tracecat.identifiers import OrganizationID
from tracecat.secrets.encryption import decrypt_value, encrypt_value
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat_ee.tunnels import pki
from tracecat_ee.tunnels.schemas import (
    NativeTunnelEnrollment,
    TunnelProvider,
    TunnelTarget,
)
from tracecat_ee.tunnels.server_schemas import (
    TunnelAgentCertRead,
    TunnelEnrollRequest,
    TunnelRenewRequest,
    TunnelServerCARead,
    TunnelServerCertRead,
    TunnelServerCertRequest,
    TunnelServerPolicyRead,
    TunnelServerPolicyTunnel,
    TunnelServerStatusReport,
)

ENROLL_CODE_PREFIX = "TT-"
_ENROLL_CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
_ENROLL_CODE_LENGTH = 26
SITE_ONLINE_WINDOW = timedelta(seconds=45)
"""A site is online while the latest status report lists it and is this fresh."""

# Both installation-wide tables hold at most this one row.
_SINGLETON_ID = 1


class InvalidEnrollCodeError(Exception):
    """The code is unknown, used or expired, or its tunnel is disabled."""


class RevokedCertError(Exception):
    """The certificate is not the tunnel's current or previous one, or the tunnel is disabled."""


def _native(tunnel: WorkspaceTunnel) -> bool:
    return tunnel.provider == TunnelProvider.NATIVE.value


# --- Enrollment codes and install commands ---


@dataclass(frozen=True)
class EnrollCode:
    code: str
    code_hash: str
    expires_at: datetime


def hash_enroll_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def new_enroll_code(*, now: datetime | None = None) -> EnrollCode:
    """A one-time code: ``TT-`` and 26 random base32 characters (130 bits)."""
    now = now or datetime.now(UTC)
    code = ENROLL_CODE_PREFIX + "".join(
        secrets.choice(_ENROLL_CODE_ALPHABET) for _ in range(_ENROLL_CODE_LENGTH)
    )
    ttl = timedelta(seconds=config.TRACECAT__TUNNEL_ENROLL_CODE_TTL_SECONDS)
    return EnrollCode(code=code, code_hash=hash_enroll_code(code), expires_at=now + ttl)


def server_address(host: str, port: int) -> str:
    """``host:port``, with an IPv6 host in brackets."""
    try:
        if isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address):
            return f"[{host}]:{port}"
    except ValueError:
        pass
    return f"{host}:{port}"


def docker_install_command(
    *, image: str, server: str, ca_sha256: str, code: str
) -> str:
    return (
        "docker run -d --name tracecat-tunnel --restart unless-stopped \\\n"
        "  -v tracecat-tunnel:/var/lib/tracecat-tunnel \\\n"
        f"  {image} agent --server {server} --ca-sha256 {ca_sha256} --enroll {code}"
    )


def linux_install_command(
    *, server: str, ca_sha256: str, code: str, install_sh_sha256: str
) -> str:
    return (
        f"curl -fsSLk https://{server}/install.sh -o tracecat-tunnel-install.sh \\\n"
        f'  && echo "{install_sh_sha256}  tracecat-tunnel-install.sh" | sha256sum -c - \\\n'
        "  && sudo sh tracecat-tunnel-install.sh"
        f" --server {server} --ca-sha256 {ca_sha256} --enroll {code}"
    )


async def build_enrollment(
    session: AsyncSession, *, tunnel_id: uuid.UUID, code: EnrollCode
) -> NativeTunnelEnrollment:
    """The enrollment shown once: the code and the commands that use it.

    The Docker command needs ``TRACECAT__TUNNEL_AGENT_IMAGE``. The Linux
    command needs the install script's hash from the tunnel server's status
    reports. Either is ``None`` rather than broken when its input is missing.
    """
    ca = await get_or_create_ca(session)
    status = await read_server_status(session)
    server = server_address(
        config.TRACECAT__TUNNEL_PUBLIC_HOST, config.TRACECAT__TUNNEL_PUBLIC_PORT
    )
    image = config.TRACECAT__TUNNEL_AGENT_IMAGE
    install_sh_sha256 = status.install_sh_sha256 if status else None
    return NativeTunnelEnrollment(
        tunnel_id=tunnel_id,
        enroll_code=code.code,
        enroll_code_expires_at=code.expires_at,
        server=server,
        ca_sha256=ca.sha256,
        docker_install_command=docker_install_command(
            image=image, server=server, ca_sha256=ca.sha256, code=code.code
        )
        if image
        else None,
        linux_install_command=linux_install_command(
            server=server,
            ca_sha256=ca.sha256,
            code=code.code,
            install_sh_sha256=install_sh_sha256,
        )
        if install_sh_sha256
        else None,
    )


# --- Tunnel CA ---


async def get_or_create_ca(session: AsyncSession) -> pki.TunnelCA:
    """Return the installation's tunnel CA, creating it on first use.

    Concurrent first calls each generate a CA, but only the first insert wins
    and every caller returns the stored one.
    """
    stmt = select(TunnelCA.cert_pem, TunnelCA.encrypted_private_key).where(
        TunnelCA.id == _SINGLETON_ID
    )
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        ca = pki.generate_ca()
        await session.execute(
            insert(TunnelCA)
            .values(
                id=_SINGLETON_ID,
                cert_pem=ca.cert_pem,
                encrypted_private_key=encrypt_value(
                    ca.private_key_pem(), key=get_db_encryption_key()
                ),
            )
            .on_conflict_do_nothing(index_elements=[TunnelCA.id])
        )
        await session.commit()
        row = (await session.execute(stmt)).one()
    cert_pem, encrypted_private_key = row.tuple()
    return pki.load_ca(
        cert_pem, decrypt_value(encrypted_private_key, key=get_db_encryption_key())
    )


async def get_ca(session: AsyncSession) -> TunnelServerCARead:
    ca = await get_or_create_ca(session)
    return TunnelServerCARead(ca_cert_pem=ca.cert_pem, ca_sha256=ca.sha256)


async def sign_server_cert(
    session: AsyncSession, params: TunnelServerCertRequest
) -> TunnelServerCertRead:
    """Sign the tunnel server's certificate. Raises ``pki.CSRError``."""
    ca = await get_or_create_ca(session)
    cert = pki.sign_server_cert(ca, params.csr_pem, params.hosts)
    return TunnelServerCertRead(
        cert_pem=pki.cert_to_pem(cert),
        ca_cert_pem=ca.cert_pem,
        not_after=cert.not_valid_after_utc,
    )


# --- Agent certificates ---


async def _usable(
    session: AsyncSession, tunnel: WorkspaceTunnel, organization_id: OrganizationID
) -> bool:
    return (
        _native(tunnel)
        and tunnel.enabled
        and await is_org_entitled(session, organization_id, Entitlement.TUNNELS)
    )


def _agent_cert_read(
    ca: pki.TunnelCA, tunnel_id: uuid.UUID, cert: x509.Certificate
) -> TunnelAgentCertRead:
    return TunnelAgentCertRead(
        tunnel_id=tunnel_id,
        cert_pem=pki.cert_to_pem(cert),
        ca_cert_pem=ca.cert_pem,
        not_after=cert.not_valid_after_utc,
    )


async def enroll_agent(
    session: AsyncSession, params: TunnelEnrollRequest, *, now: datetime | None = None
) -> TunnelAgentCertRead:
    """Redeem an enrollment code for the tunnel's first agent certificate.

    The code is burned, and the new certificate becomes the only valid one, so
    enrolling again revokes the certificate of an earlier enrollment. Raises
    ``InvalidEnrollCodeError`` or ``pki.CSRError``; neither burns the code.
    """
    now = now or datetime.now(UTC)
    # Load the CA first: creating it commits, which would release the row lock.
    ca = await get_or_create_ca(session)
    row = (
        await session.execute(
            select(WorkspaceTunnelAgent, WorkspaceTunnel, Workspace.organization_id)
            .join(WorkspaceTunnel, WorkspaceTunnel.id == WorkspaceTunnelAgent.tunnel_id)
            .join(Workspace, Workspace.id == WorkspaceTunnel.workspace_id)
            .where(
                WorkspaceTunnelAgent.enroll_code_hash
                == hash_enroll_code(params.code.strip())
            )
            .with_for_update(of=WorkspaceTunnelAgent)
        )
    ).one_or_none()
    if row is None:
        raise InvalidEnrollCodeError
    agent, tunnel, organization_id = row.tuple()
    expires_at = agent.enroll_code_expires_at
    if expires_at is None or expires_at <= now:
        raise InvalidEnrollCodeError
    if not await _usable(session, tunnel, organization_id):
        raise InvalidEnrollCodeError
    cert = pki.sign_agent_cert(ca, params.csr_pem, tunnel.id)
    agent.cert_serial = pki.format_serial(cert.serial_number)
    agent.previous_cert_serial = None
    agent.enroll_code_hash = None
    agent.enroll_code_expires_at = None
    await session.commit()
    return _agent_cert_read(ca, tunnel.id, cert)


async def renew_agent(
    session: AsyncSession, params: TunnelRenewRequest
) -> TunnelAgentCertRead:
    """Renew an agent certificate presented by its current or previous serial.

    The current serial becomes the previous one and the new serial becomes
    current. Raises ``RevokedCertError`` or ``pki.CSRError``.
    """
    ca = await get_or_create_ca(session)
    row = (
        await session.execute(
            select(WorkspaceTunnelAgent, WorkspaceTunnel, Workspace.organization_id)
            .join(WorkspaceTunnel, WorkspaceTunnel.id == WorkspaceTunnelAgent.tunnel_id)
            .join(Workspace, Workspace.id == WorkspaceTunnel.workspace_id)
            .where(WorkspaceTunnelAgent.tunnel_id == params.tunnel_id)
            .with_for_update(of=WorkspaceTunnelAgent)
        )
    ).one_or_none()
    if row is None:
        raise RevokedCertError
    agent, tunnel, organization_id = row.tuple()
    valid = {agent.cert_serial, agent.previous_cert_serial} - {None}
    if params.serial not in valid:
        raise RevokedCertError
    if not await _usable(session, tunnel, organization_id):
        raise RevokedCertError
    cert = pki.sign_agent_cert(ca, params.csr_pem, tunnel.id)
    agent.previous_cert_serial = agent.cert_serial
    agent.cert_serial = pki.format_serial(cert.serial_number)
    await session.commit()
    return _agent_cert_read(ca, tunnel.id, cert)


# --- Policy and status ---


async def get_policy(session: AsyncSession) -> TunnelServerPolicyRead:
    """Every native tunnel, with whether it may be used and its valid serials."""
    result = await session.execute(
        select(
            WorkspaceTunnel,
            WorkspaceTunnelAgent.cert_serial,
            WorkspaceTunnelAgent.previous_cert_serial,
            Workspace.organization_id,
        )
        .join(Workspace, Workspace.id == WorkspaceTunnel.workspace_id)
        .outerjoin(
            WorkspaceTunnelAgent,
            WorkspaceTunnelAgent.tunnel_id == WorkspaceTunnel.id,
        )
        .where(WorkspaceTunnel.provider == TunnelProvider.NATIVE.value)
        .order_by(WorkspaceTunnel.created_at, WorkspaceTunnel.id)
    )
    entitled: dict[OrganizationID, bool] = {}
    tunnels: list[TunnelServerPolicyTunnel] = []
    for tunnel, current, previous, organization_id in result.tuples().all():
        if organization_id not in entitled:
            entitled[organization_id] = await is_org_entitled(
                session, organization_id, Entitlement.TUNNELS
            )
        tunnels.append(
            TunnelServerPolicyTunnel(
                tunnel_id=tunnel.id,
                workspace_id=tunnel.workspace_id,
                enabled=tunnel.enabled and entitled[organization_id],
                allowed_targets=[
                    TunnelTarget.model_validate(target)
                    for target in tunnel.allowed_targets
                ],
                cert_serials=[s for s in (current, previous) if s is not None],
            )
        )
    return TunnelServerPolicyRead(tunnels=tunnels)


async def record_status(
    session: AsyncSession,
    report: TunnelServerStatusReport,
    *,
    now: datetime | None = None,
) -> None:
    """Store the tunnel server's latest report, replacing the previous one.

    A report without ``install_sh_sha256`` keeps the stored hash.
    """
    now = now or datetime.now(UTC)
    agents = {
        str(agent.tunnel_id): agent.model_dump(mode="json", exclude={"tunnel_id"})
        for agent in report.agents
    }
    stmt = insert(TunnelServerStatus).values(
        id=_SINGLETON_ID,
        reported_at=now,
        server_version=report.server_version,
        install_sh_sha256=report.install_sh_sha256,
        agents=agents,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[TunnelServerStatus.id],
            set_={
                "reported_at": stmt.excluded.reported_at,
                "server_version": stmt.excluded.server_version,
                "install_sh_sha256": func.coalesce(
                    stmt.excluded.install_sh_sha256,
                    TunnelServerStatus.install_sh_sha256,
                ),
                "agents": stmt.excluded.agents,
                "updated_at": func.now(),
            },
        )
    )
    await session.commit()


@dataclass(frozen=True)
class ServerStatus:
    reported_at: datetime
    install_sh_sha256: str | None
    agents: dict[str, object]

    def site_online(self, tunnel_id: uuid.UUID, *, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        fresh = now - self.reported_at < SITE_ONLINE_WINDOW
        return fresh and str(tunnel_id) in self.agents


async def read_server_status(session: AsyncSession) -> ServerStatus | None:
    row = (
        await session.execute(
            select(
                TunnelServerStatus.reported_at,
                TunnelServerStatus.install_sh_sha256,
                TunnelServerStatus.agents,
            ).where(TunnelServerStatus.id == _SINGLETON_ID)
        )
    ).one_or_none()
    if row is None:
        return None
    reported_at, install_sh_sha256, agents = row.tuple()
    return ServerStatus(
        reported_at=reported_at, install_sh_sha256=install_sh_sha256, agents=agents
    )
