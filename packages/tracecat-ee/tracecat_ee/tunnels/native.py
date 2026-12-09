"""Native tunnels: enrollment, certificates, policy and site status.

A native tunnel needs no third-party service. A site agent enrolls once with a
one-time code, receives a client certificate signed by the installation's
tunnel CA, and keeps one TLS connection open to the tunnel server. The tunnel
server calls the internal API backed by this module; it stores nothing itself.

This module owns every piece of native tunnel state. Workspace callers handle
permissions, the caller's entitlement and audit logging; the tunnel server's
requests have no caller, so enrollment, renewal and policy check the tunnel's
organization entitlement here.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import secrets
import shlex
import string
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography import x509
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import TunnelCA, TunnelServerStatus, Workspace, WorkspaceTunnel
from tracecat.secrets.encryption import decrypt_value, encrypt_value
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat_ee.tunnels import pki
from tracecat_ee.tunnels.gateways import require_public_host
from tracecat_ee.tunnels.schemas import (
    NativeTunnelEnrollment,
    TunnelProvider,
    deserialize_targets,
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


# --- Enrollment codes and install commands ---


@dataclass(frozen=True, slots=True)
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


def agent_instance_id(tunnel_id: uuid.UUID) -> str:
    """The first 8 hex characters of the tunnel ID.

    Names the agent's container, volume, service or Kubernetes objects, so
    agents for different tunnels on one host get separate names and
    identities. Native tunnel IDs are random UUIDs (version 4), so these are 32
    random bits: two of ten tunnels on one host share a prefix about once in
    100 million installs. The tunnel server's install script takes it as
    ``--instance``, which allows at most 40 characters.
    """
    return tunnel_id.hex[:8]


def docker_install_command(
    *, tunnel_id: uuid.UUID, image: str, server: str, ca_sha256: str, code: str
) -> str:
    name = f"tracecat-tunnel-{agent_instance_id(tunnel_id)}"
    image, server, ca_sha256, code = map(shlex.quote, (image, server, ca_sha256, code))
    return (
        f"docker run -d --name {name} --restart unless-stopped \\\n"
        f"  -v {name}:/var/lib/tracecat-tunnel \\\n"
        f"  {image} agent --server {server} --ca-sha256 {ca_sha256} --enroll {code}"
    )


_KUBERNETES_MANIFEST = string.Template("""\
apiVersion: v1
kind: Secret
metadata:
  name: $name
  labels: {app.kubernetes.io/name: tracecat-tunnel, app.kubernetes.io/instance: $name}
type: Opaque
stringData:
  enroll-code: $code
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: $name
  labels: {app.kubernetes.io/name: tracecat-tunnel, app.kubernetes.io/instance: $name}
spec:
  accessModes: [ReadWriteOnce]
  resources: {requests: {storage: 64Mi}}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: $name
  labels: {app.kubernetes.io/name: tracecat-tunnel, app.kubernetes.io/instance: $name}
spec:
  replicas: 1
  strategy: {type: Recreate}
  selector:
    matchLabels: {app.kubernetes.io/instance: $name}
  template:
    metadata:
      labels: {app.kubernetes.io/name: tracecat-tunnel, app.kubernetes.io/instance: $name}
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: 65532
        runAsGroup: 65532
        fsGroup: 65532
        seccompProfile: {type: RuntimeDefault}
      containers:
        - name: agent
          image: $image
          args: ["agent", "--server", $server, "--ca-sha256", $ca_sha256]
          env:
            - name: TRACECAT_TUNNEL_ENROLL_CODE
              valueFrom: {secretKeyRef: {name: $name, key: enroll-code}}
          volumeMounts:
            - {name: state, mountPath: /var/lib/tracecat-tunnel}
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: [ALL]}
          resources:
            requests: {cpu: 10m, memory: 32Mi}
            limits: {memory: 256Mi}
      volumes:
        - name: state
          persistentVolumeClaim: {claimName: $name}
""")
"""The site agent as a Kubernetes Deployment. One replica with the Recreate
strategy, so two agents never share an identity; a PersistentVolumeClaim keeps
the agent's key and certificate across restarts, after which the spent code in
the Secret is ignored."""


def _yaml_str(value: str) -> str:
    """A YAML double-quoted scalar. JSON strings are valid YAML, escapes included."""
    return json.dumps(value)


def kubernetes_install_command(
    *, tunnel_id: uuid.UUID, image: str, server: str, ca_sha256: str, code: str
) -> str:
    """``kubectl apply`` with the agent's manifest in a quoted heredoc.

    The heredoc delimiter is quoted, so the shell expands nothing inside it;
    every inserted value is a YAML double-quoted scalar, and none can contain
    a line break that would end the heredoc early. The tunnel server's
    certificate comes from the private tunnel CA, which kubectl would refuse,
    so the manifest is rendered here rather than served by the tunnel server.
    """
    manifest = _KUBERNETES_MANIFEST.substitute(
        name=f"tracecat-tunnel-{agent_instance_id(tunnel_id)}",
        code=_yaml_str(code),
        image=_yaml_str(image),
        server=_yaml_str(server),
        ca_sha256=_yaml_str(ca_sha256),
    )
    return f"kubectl apply -f - <<'EOF'\n{manifest}EOF"


def linux_install_command(
    *,
    tunnel_id: uuid.UUID,
    server: str,
    ca_sha256: str,
    code: str,
    install_sh_sha256: str,
) -> str:
    """The install script as a service named for the tunnel (``--instance``)."""
    server, ca_sha256, code, install_sh_sha256, instance = map(
        shlex.quote,
        (server, ca_sha256, code, install_sh_sha256, agent_instance_id(tunnel_id)),
    )
    return (
        f"curl -fsSLk https://{server}/install.sh -o tracecat-tunnel-install.sh \\\n"
        f'  && echo "{install_sh_sha256}  tracecat-tunnel-install.sh" | sha256sum -c - \\\n'
        "  && sudo sh tracecat-tunnel-install.sh"
        f" --server {server} --ca-sha256 {ca_sha256} --enroll {code}"
        f" --instance {instance}"
    )


async def start_enrollment(
    session: AsyncSession, tunnel: WorkspaceTunnel
) -> NativeTunnelEnrollment:
    """Give the tunnel a new one-time code and build the commands that use it.

    Replaces any unused code; the agent's certificates are untouched until a
    site enrolls. Changes ``tunnel`` without committing, and builds everything
    first, so the caller commits only once the shown-once code can be returned.

    The Docker and Kubernetes commands need ``TRACECAT__TUNNEL_AGENT_IMAGE``.
    The Linux command needs the install script's hash from the tunnel server's
    status reports. Each is ``None`` rather than broken when its input is
    missing.
    """
    code = new_enroll_code()
    ca = await get_or_create_ca(session)
    status = await read_server_status(session)
    server = server_address(require_public_host(), config.TRACECAT__TUNNEL_PUBLIC_PORT)
    image = config.TRACECAT__TUNNEL_AGENT_IMAGE
    install_sh_sha256 = status.install_sh_sha256 if status else None
    enrollment = NativeTunnelEnrollment(
        tunnel_id=tunnel.id,
        enroll_code=code.code,
        enroll_code_expires_at=code.expires_at,
        server=server,
        ca_sha256=ca.sha256,
        docker_install_command=docker_install_command(
            tunnel_id=tunnel.id,
            image=image,
            server=server,
            ca_sha256=ca.sha256,
            code=code.code,
        )
        if image
        else None,
        kubernetes_install_command=kubernetes_install_command(
            tunnel_id=tunnel.id,
            image=image,
            server=server,
            ca_sha256=ca.sha256,
            code=code.code,
        )
        if image
        else None,
        linux_install_command=linux_install_command(
            tunnel_id=tunnel.id,
            server=server,
            ca_sha256=ca.sha256,
            code=code.code,
            install_sh_sha256=install_sh_sha256,
        )
        if install_sh_sha256
        else None,
    )
    tunnel.enroll_code_hash = code.code_hash
    tunnel.enroll_code_expires_at = code.expires_at
    return enrollment


# --- Tunnel CA ---


async def _read_ca(session: AsyncSession) -> pki.TunnelCA | None:
    row = (
        await session.execute(
            select(TunnelCA.cert_pem, TunnelCA.encrypted_private_key).where(
                TunnelCA.id == _SINGLETON_ID
            )
        )
    ).one_or_none()
    if row is None:
        return None
    cert_pem, encrypted_private_key = row.tuple()
    return pki.load_ca(
        cert_pem, decrypt_value(encrypted_private_key, key=get_db_encryption_key())
    )


async def get_or_create_ca(session: AsyncSession) -> pki.TunnelCA:
    """Return the installation's tunnel CA, creating it on first use.

    Only reads through ``session``. Creation happens in a separate short
    session, so it never commits the caller's transaction. Concurrent first
    calls each generate a CA, but only the first insert wins and every caller
    returns the stored one.
    """
    if (ca := await _read_ca(session)) is not None:
        return ca
    new_ca = pki.generate_ca()
    # A separate short session, so creating the CA never commits the caller's.
    async with get_async_session_bypass_rls_context_manager() as writer:
        await writer.execute(
            insert(TunnelCA)
            .values(
                id=_SINGLETON_ID,
                cert_pem=new_ca.cert_pem,
                encrypted_private_key=encrypt_value(
                    new_ca.private_key_pem(), key=get_db_encryption_key()
                ),
            )
            .on_conflict_do_nothing(index_elements=[TunnelCA.id])
        )
        await writer.commit()
        stored = await _read_ca(writer)
    if stored is None:
        raise RuntimeError("Tunnel CA was not stored")
    return stored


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


async def _lock_usable_tunnel(
    session: AsyncSession, condition: ColumnElement[bool]
) -> WorkspaceTunnel | None:
    """Lock the native tunnel matching ``condition``, if it may be used now.

    The row lock serializes enrollment and renewal of one tunnel. Two requests
    can't both redeem one code: the second finds it burned. Two renewals with
    the same serial run one after the other; the second still succeeds,
    because that serial has become the previous one.
    """
    row = (
        await session.execute(
            select(WorkspaceTunnel, Workspace.organization_id)
            .join(Workspace, Workspace.id == WorkspaceTunnel.workspace_id)
            .where(WorkspaceTunnel.provider == TunnelProvider.NATIVE.value, condition)
            .with_for_update(of=WorkspaceTunnel)
        )
    ).one_or_none()
    if row is None:
        return None
    tunnel, organization_id = row.tuple()
    if not tunnel.enabled or not await is_org_entitled(
        session, organization_id, Entitlement.TUNNELS
    ):
        return None
    return tunnel


async def _issue_agent_cert(
    session: AsyncSession,
    ca: pki.TunnelCA,
    tunnel: WorkspaceTunnel,
    csr_pem: str,
    *,
    previous_serial: str | None,
    burn_code: bool = False,
) -> TunnelAgentCertRead:
    """Sign a certificate, make it the tunnel's current one, and commit.

    Signing comes first, so a bad CSR (``pki.CSRError``) changes nothing.
    """
    cert: x509.Certificate = pki.sign_agent_cert(ca, csr_pem, tunnel.id)
    if burn_code:
        tunnel.enroll_code_hash = None
        tunnel.enroll_code_expires_at = None
    tunnel.previous_cert_serial = previous_serial
    tunnel.cert_serial = pki.format_serial(cert.serial_number)
    await session.commit()
    return TunnelAgentCertRead(
        tunnel_id=tunnel.id,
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
    ca = await get_or_create_ca(session)
    tunnel = await _lock_usable_tunnel(
        session,
        WorkspaceTunnel.enroll_code_hash == hash_enroll_code(params.code.strip()),
    )
    expires_at = tunnel.enroll_code_expires_at if tunnel else None
    if tunnel is None or expires_at is None or expires_at <= now:
        raise InvalidEnrollCodeError
    return await _issue_agent_cert(
        session, ca, tunnel, params.csr_pem, previous_serial=None, burn_code=True
    )


async def renew_agent(
    session: AsyncSession, params: TunnelRenewRequest
) -> TunnelAgentCertRead:
    """Renew an agent certificate presented by its current or previous serial.

    The current serial becomes the previous one and the new serial becomes
    current. Raises ``RevokedCertError`` or ``pki.CSRError``.
    """
    ca = await get_or_create_ca(session)
    tunnel = await _lock_usable_tunnel(session, WorkspaceTunnel.id == params.tunnel_id)
    if tunnel is None or params.serial not in (
        tunnel.cert_serial,
        tunnel.previous_cert_serial,
    ):
        raise RevokedCertError
    return await _issue_agent_cert(
        session, ca, tunnel, params.csr_pem, previous_serial=tunnel.cert_serial
    )


# --- Policy and status ---


async def get_policy(session: AsyncSession) -> TunnelServerPolicyRead:
    """Every native tunnel, with whether it may be used and its valid serials."""
    result = await session.execute(
        select(WorkspaceTunnel, Workspace.organization_id)
        .join(Workspace, Workspace.id == WorkspaceTunnel.workspace_id)
        .where(WorkspaceTunnel.provider == TunnelProvider.NATIVE.value)
        .order_by(WorkspaceTunnel.created_at, WorkspaceTunnel.id)
    )
    entitled: dict[uuid.UUID, bool] = {}
    tunnels: list[TunnelServerPolicyTunnel] = []
    for tunnel, organization_id in result.tuples().all():
        if organization_id not in entitled:
            entitled[organization_id] = await is_org_entitled(
                session, organization_id, Entitlement.TUNNELS
            )
        serials = (tunnel.cert_serial, tunnel.previous_cert_serial)
        tunnels.append(
            TunnelServerPolicyTunnel(
                tunnel_id=tunnel.id,
                workspace_id=tunnel.workspace_id,
                enabled=tunnel.enabled and entitled[organization_id],
                allowed_targets=deserialize_targets(tunnel.allowed_targets),
                cert_serials=[s for s in serials if s is not None],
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

    Only the connected tunnels and the install script hash are kept. A report
    without ``install_sh_sha256`` keeps the stored hash.
    """
    now = now or datetime.now(UTC)
    online = sorted({agent.tunnel_id for agent in report.agents})
    stmt = insert(TunnelServerStatus).values(
        id=_SINGLETON_ID,
        reported_at=now,
        install_sh_sha256=report.install_sh_sha256,
        online_tunnel_ids=online,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[TunnelServerStatus.id],
            set_={
                "reported_at": stmt.excluded.reported_at,
                "install_sh_sha256": func.coalesce(
                    stmt.excluded.install_sh_sha256,
                    TunnelServerStatus.install_sh_sha256,
                ),
                "online_tunnel_ids": stmt.excluded.online_tunnel_ids,
                "updated_at": func.now(),
            },
        )
    )
    await session.commit()


@dataclass(frozen=True, slots=True)
class ServerStatus:
    reported_at: datetime
    install_sh_sha256: str | None
    online_tunnel_ids: frozenset[uuid.UUID]

    def site_online(self, tunnel_id: uuid.UUID, *, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        fresh = now - self.reported_at < SITE_ONLINE_WINDOW
        return fresh and tunnel_id in self.online_tunnel_ids


async def read_server_status(session: AsyncSession) -> ServerStatus | None:
    row = (
        await session.execute(
            select(
                TunnelServerStatus.reported_at,
                TunnelServerStatus.install_sh_sha256,
                TunnelServerStatus.online_tunnel_ids,
            ).where(TunnelServerStatus.id == _SINGLETON_ID)
        )
    ).one_or_none()
    if row is None:
        return None
    reported_at, install_sh_sha256, online = row.tuple()
    return ServerStatus(
        reported_at=reported_at,
        install_sh_sha256=install_sh_sha256,
        online_tunnel_ids=frozenset(online),
    )


async def site_online(session: AsyncSession, tunnel_id: uuid.UUID) -> bool:
    """Whether the tunnel's site agent is connected to the tunnel server now."""
    status = await read_server_status(session)
    return status is not None and status.site_online(tunnel_id)
