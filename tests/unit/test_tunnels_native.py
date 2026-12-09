"""Native tunnels: the tunnel CA, enrollment, renewal, policy, status and routing.

The internal API shapes, certificate profiles and the proxy token key are a
contract with the tunnel server, so several tests pin exact values.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import get_args
from unittest.mock import AsyncMock, MagicMock

import httpx
import jwt
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.tunnels import native, pki, routing
from tracecat_ee.tunnels import router as tunnels_router_module
from tracecat_ee.tunnels import service as service_module
from tracecat_ee.tunnels.gateways import (
    TunnelGatewayUnavailableError,
    public_host,
    validate_gateway_config,
)
from tracecat_ee.tunnels.router import router as tunnels_router
from tracecat_ee.tunnels.routing import TunnelRouteError, resolve_tunnel_route
from tracecat_ee.tunnels.schemas import (
    NativeTunnelCreate,
    NativeTunnelCreated,
    TunnelCreate,
    TunnelUpdate,
)
from tracecat_ee.tunnels.server_router import (
    TUNNEL_SERVER_KEY_HEADER,
)
from tracecat_ee.tunnels.server_router import router as tunnel_server_router
from tracecat_ee.tunnels.server_schemas import (
    TunnelEnrollRequest,
    TunnelRenewRequest,
    TunnelServerCertRequest,
    TunnelServerStatusReport,
)
from tracecat_ee.tunnels.service import TunnelsService
from tracecat_ee.tunnels.tokens import (
    TunnelTokenError,
    derive_proxy_token_key,
    verify_tunnel_token,
)

from tests.unit.test_tunnel_pki import load_cert, make_csr
from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.auth.types import Role
from tracecat.db.engine import (
    get_async_session,
    get_async_session_bypass_rls,
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.models import Organization, TunnelCA, Workspace, WorkspaceTunnel
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

PUBLIC_HOST = "tunnels.example.com"
AGENT_IMAGE = "registry.example.com/tunnel-agent:1.0.0"
INSTALL_SH_SHA256 = "ab" * 32
TUNNEL_SERVER_KEY = "synthetic-tunnel-server-key-" + "k" * 16
TARGETS = [{"host": "splunk.internal", "ports": [8089]}]
NATIVE_BODY = {"name": "onprem", "allowed_targets": TARGETS}
PANGOLIN_BODY = {
    "name": "pangolin",
    "endpoint": "https://pangolin.example.com",
    "client_id": "c",
    "client_secret": "s",
    "allowed_targets": TARGETS,
}


@pytest.fixture(autouse=True)
def tunnel_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "server")
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_PUBLIC_HOST", PUBLIC_HOST)
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_PUBLIC_PORT", 443)
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_AGENT_IMAGE", AGENT_IMAGE)
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_HOST_TEMPLATE", "127.0.0.1")
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_PORT", 8080)
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_SERVER_KEY", TUNNEL_SERVER_KEY)
    monkeypatch.setattr(service_module, "sync_gateway", AsyncMock())
    monkeypatch.setattr(service_module, "delete_gateway", AsyncMock())


@pytest.fixture(autouse=True)
def entitled(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The one place entitlement is patched: every check reads this mock."""
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(TunnelsService, "has_entitlement", mock)
    monkeypatch.setattr(native, "is_org_entitled", mock)
    monkeypatch.setattr(routing, "is_org_entitled", mock)
    monkeypatch.setattr(
        tunnels_router_module, "check_entitlement", AsyncMock(return_value=None)
    )
    return mock


@pytest.fixture
def use_test_session(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncSession:
    """Run code that opens its own sessions (CA creation, routing) on the test session."""

    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        yield session

    for module in (native, routing):
        monkeypatch.setattr(
            module, "get_async_session_bypass_rls_context_manager", _session
        )
    return session


@pytest.fixture
def service(
    session: AsyncSession, svc_role: Role, use_test_session: AsyncSession
) -> TunnelsService:
    return TunnelsService(session=session, role=svc_role)


def _serial(pem: str) -> str:
    return format(load_cert(pem).serial_number, "x")


async def _create(service: TunnelsService, name: str = "onprem") -> NativeTunnelCreated:
    return await service.create_native_tunnel(
        NativeTunnelCreate.model_validate({"name": name, "allowed_targets": TARGETS})
    )


async def _reload(session: AsyncSession, tunnel_id: uuid.UUID) -> WorkspaceTunnel:
    result = await session.execute(
        select(WorkspaceTunnel)
        .where(WorkspaceTunnel.id == tunnel_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _enroll(session: AsyncSession, code: str) -> str:
    """Enroll with ``code`` and return the new certificate's serial."""
    enrolled = await native.enroll_agent(
        session, TunnelEnrollRequest(code=code, csr_pem=make_csr())
    )
    return _serial(enrolled.cert_pem)


# --- Configuration ---


def test_server_backend_rejects_per_tunnel_host_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validate_gateway_config()
    monkeypatch.setattr(
        config, "TRACECAT__TUNNEL_GATEWAY_HOST_TEMPLATE", "tunnel-{tunnel_id}.svc"
    )
    with pytest.raises(ValueError, match="without \\{tunnel_id\\}"):
        validate_gateway_config()
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "kubernetes")
    validate_gateway_config()


@pytest.mark.parametrize("key", ["", "k" * 31])
def test_server_backend_requires_tunnel_server_key(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_SERVER_KEY", key)
    with pytest.raises(ValueError, match="TRACECAT__TUNNEL_SERVER_KEY"):
        validate_gateway_config()
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "kubernetes")
    validate_gateway_config()


@pytest.mark.parametrize("host", ["bad host", "*.example.com"])
def test_server_backend_rejects_invalid_public_host(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_PUBLIC_HOST", host)
    with pytest.raises(ValueError, match="TRACECAT__TUNNEL_PUBLIC_HOST"):
        validate_gateway_config()


def test_public_host_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_PUBLIC_HOST", "Tunnels.Example.com.")
    assert public_host() == "tunnels.example.com"


def test_create_audits_the_new_tunnel_id() -> None:
    tunnel = MagicMock()
    tunnel.id = uuid.uuid4()
    result = MagicMock(tunnel=tunnel)
    assert service_module._created_tunnel_audit(result).resource_id == tunnel.id


# --- Tunnel CA ---


async def test_ca_is_created_once_and_reused(use_test_session: AsyncSession) -> None:
    session = use_test_session
    first = await native.get_or_create_ca(session)
    second = await native.get_or_create_ca(session)

    assert first.sha256 == second.sha256
    row = (await session.execute(select(TunnelCA))).scalar_one()
    assert b"PRIVATE KEY" not in row.encrypted_private_key
    ca = await native.get_ca(session)
    assert ca.ca_sha256 == first.sha256
    assert ca.ca_cert_pem == first.cert_pem


async def test_server_cert_logic(use_test_session: AsyncSession) -> None:
    session = use_test_session
    signed = await native.sign_server_cert(
        session, TunnelServerCertRequest(csr_pem=make_csr(), hosts=[PUBLIC_HOST])
    )
    ca = await native.get_or_create_ca(session)

    load_cert(signed.cert_pem).verify_directly_issued_by(ca.cert)
    assert signed.ca_cert_pem == ca.cert_pem
    assert signed.not_after == load_cert(signed.cert_pem).not_valid_after_utc
    assert signed.model_dump(mode="json")["not_after"].endswith("Z")


# --- Creating native tunnels ---


async def test_create_native_tunnel_returns_code_and_commands_once(
    service: TunnelsService, session: AsyncSession
) -> None:
    created = await _create(service)
    enrollment = created.enrollment
    ca = await native.get_or_create_ca(session)

    assert created.tunnel.provider == "native"
    assert created.tunnel.endpoint is None
    assert created.tunnel.client_id is None
    assert enrollment.server == f"{PUBLIC_HOST}:443"
    assert enrollment.ca_sha256 == ca.sha256
    assert enrollment.docker_install_command == native.docker_install_command(
        tunnel_id=created.tunnel.id,
        image=AGENT_IMAGE,
        server=f"{PUBLIC_HOST}:443",
        ca_sha256=ca.sha256,
        code=enrollment.enroll_code,
    )
    assert enrollment.kubernetes_install_command == native.kubernetes_install_command(
        tunnel_id=created.tunnel.id,
        image=AGENT_IMAGE,
        server=f"{PUBLIC_HOST}:443",
        ca_sha256=ca.sha256,
        code=enrollment.enroll_code,
    )
    # No status report yet, so no install script hash: no Linux command.
    assert enrollment.linux_install_command is None

    tunnel = await _reload(session, created.tunnel.id)
    assert tunnel.enroll_code_hash == native.hash_enroll_code(enrollment.enroll_code)
    assert tunnel.enroll_code_hash != enrollment.enroll_code
    assert tunnel.enroll_code_expires_at == enrollment.enroll_code_expires_at


async def test_create_without_agent_image_has_no_image_commands(
    service: TunnelsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_AGENT_IMAGE", "")
    created = await _create(service)
    assert created.enrollment.docker_install_command is None
    assert created.enrollment.kubernetes_install_command is None


async def test_failed_enrollment_saves_no_tunnel(
    service: TunnelsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CA failure saves nothing, so no shown-once code is lost and a retry works."""
    real_get_or_create_ca = native.get_or_create_ca
    failing = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(native, "get_or_create_ca", failing)
    with pytest.raises(RuntimeError):
        await _create(service)
    with pytest.raises(TracecatNotFoundError):
        await service.get_tunnel_by_name("onprem")

    monkeypatch.setattr(native, "get_or_create_ca", real_get_or_create_ca)
    assert (await _create(service)).tunnel.name == "onprem"


@pytest.mark.parametrize(
    ("backend", "host", "match"),
    [
        ("kubernetes", PUBLIC_HOST, "tunnel server"),
        ("none", PUBLIC_HOST, "tunnel server"),
        ("server", "", "TRACECAT__TUNNEL_PUBLIC_HOST"),
    ],
)
async def test_create_native_needs_tunnel_server(
    service: TunnelsService,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    host: str,
    match: str,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", backend)
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_PUBLIC_HOST", host)
    with pytest.raises(TunnelGatewayUnavailableError, match=match):
        await _create(service)


async def test_reissued_code_replaces_unused_code_and_has_linux_command(
    service: TunnelsService, session: AsyncSession
) -> None:
    created = await _create(service)
    await native.record_status(
        session, TunnelServerStatusReport(install_sh_sha256=INSTALL_SH_SHA256)
    )
    tunnel = await service.get_tunnel(created.tunnel.id)

    reissued = await service.issue_enroll_code(tunnel)

    assert reissued.enroll_code != created.enrollment.enroll_code
    assert reissued.linux_install_command is not None
    assert INSTALL_SH_SHA256 in reissued.linux_install_command
    assert reissued.enroll_code in reissued.linux_install_command
    with pytest.raises(native.InvalidEnrollCodeError):
        await _enroll(session, created.enrollment.enroll_code)


async def test_provider_specific_operations_reject_the_other_provider(
    service: TunnelsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await _create(service)
    native_tunnel = await service.get_tunnel(created.tunnel.id)
    with pytest.raises(TracecatValidationError, match="Only Pangolin"):
        await service.issue_gateway_key(native_tunnel)
    with pytest.raises(TracecatValidationError):
        await service.update_tunnel(
            native_tunnel, TunnelUpdate.model_validate({"client_id": "x"})
        )

    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "kubernetes")
    pangolin = await service.create_tunnel(TunnelCreate.model_validate(PANGOLIN_BODY))
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "server")
    with pytest.raises(TracecatValidationError, match="Only native"):
        await service.issue_enroll_code(pangolin)


async def test_native_targets_can_change_and_disabled_tunnels_get_no_code(
    service: TunnelsService,
) -> None:
    created = await _create(service)
    tunnel = await service.get_tunnel(created.tunnel.id)
    updated = await service.update_tunnel(
        tunnel,
        TunnelUpdate.model_validate(
            {"allowed_targets": [{"host": "10.0.0.5", "ports": [443]}]}
        ),
    )
    assert updated.allowed_targets == [{"host": "10.0.0.5", "ports": [443]}]

    await service.update_tunnel(tunnel, TunnelUpdate(enabled=False))
    with pytest.raises(TracecatValidationError, match="Turn the tunnel on"):
        await service.issue_enroll_code(tunnel)


async def test_pangolin_rows_require_pangolin_settings(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    """The database refuses a Pangolin tunnel without its endpoint and client."""
    session.add(
        WorkspaceTunnel(
            workspace_id=svc_workspace.id,
            name="broken",
            provider="pangolin",
            allowed_targets=TARGETS,
        )
    )
    with pytest.raises(IntegrityError, match="pangolin_settings"):
        await session.commit()
    await session.rollback()


async def test_pangolin_create_rejects_native_provider() -> None:
    with pytest.raises(ValidationError):
        TunnelCreate.model_validate({**PANGOLIN_BODY, "provider": "native"})


# --- Enrollment and renewal ---


async def test_enroll_burns_code_and_sets_current_serial(
    service: TunnelsService, session: AsyncSession
) -> None:
    created = await _create(service)
    code = created.enrollment.enroll_code

    enrolled = await native.enroll_agent(
        session, TunnelEnrollRequest(code=code, csr_pem=make_csr())
    )

    assert enrolled.tunnel_id == created.tunnel.id
    assert load_cert(enrolled.cert_pem).subject.rfc4514_string() == (
        f"CN={created.tunnel.id}"
    )
    tunnel = await _reload(session, created.tunnel.id)
    assert tunnel.cert_serial == _serial(enrolled.cert_pem)
    assert tunnel.previous_cert_serial is None
    assert tunnel.enroll_code_hash is None
    with pytest.raises(native.InvalidEnrollCodeError):
        await _enroll(session, code)


async def test_enroll_rejects_unknown_expired_and_disabled(
    service: TunnelsService, session: AsyncSession, entitled: AsyncMock
) -> None:
    with pytest.raises(native.InvalidEnrollCodeError):
        await _enroll(session, "TT-UNKNOWN")

    created = await _create(service)
    code = created.enrollment.enroll_code
    later = created.enrollment.enroll_code_expires_at + timedelta(seconds=1)
    with pytest.raises(native.InvalidEnrollCodeError):
        await native.enroll_agent(
            session, TunnelEnrollRequest(code=code, csr_pem=make_csr()), now=later
        )

    tunnel = await service.get_tunnel(created.tunnel.id)
    await service.update_tunnel(tunnel, TunnelUpdate(enabled=False))
    with pytest.raises(native.InvalidEnrollCodeError):
        await _enroll(session, code)

    await service.update_tunnel(tunnel, TunnelUpdate(enabled=True))
    entitled.return_value = False
    with pytest.raises(native.InvalidEnrollCodeError):
        await _enroll(session, code)

    # None of the failures, nor a bad CSR, burned the code.
    entitled.return_value = True
    with pytest.raises(pki.CSRError):
        await native.enroll_agent(
            session, TunnelEnrollRequest(code=code, csr_pem="garbage")
        )
    await _enroll(session, code)


async def test_concurrent_redemption_issues_one_certificate(
    svc_workspace: Workspace,
) -> None:
    """Two agents racing with one code: the row lock lets exactly one enroll.

    Uses real sessions on separate connections, as the internal API does.
    """
    code = native.new_enroll_code()
    tunnel_id = uuid.uuid4()
    async with get_async_session_bypass_rls_context_manager() as setup:
        had_ca = await setup.scalar(select(TunnelCA.id)) is not None
        setup.add(
            WorkspaceTunnel(
                id=tunnel_id,
                workspace_id=svc_workspace.id,
                name=f"race-{tunnel_id.hex[:8]}",
                provider="native",
                allowed_targets=TARGETS,
                enabled=True,
                enroll_code_hash=code.code_hash,
                enroll_code_expires_at=code.expires_at,
            )
        )
        await setup.commit()

    async def redeem() -> str | None:
        async with get_async_session_bypass_rls_context_manager() as session:
            try:
                return await _enroll(session, code.code)
            except native.InvalidEnrollCodeError:
                return None

    try:
        results = await asyncio.gather(redeem(), redeem())
    finally:
        async with get_async_session_bypass_rls_context_manager() as cleanup:
            await cleanup.execute(
                delete(WorkspaceTunnel).where(WorkspaceTunnel.id == tunnel_id)
            )
            if not had_ca:
                await cleanup.execute(delete(TunnelCA))
            await cleanup.commit()

    assert len([serial for serial in results if serial is not None]) == 1


async def test_renew_rotates_current_and_previous_serials(
    service: TunnelsService, session: AsyncSession
) -> None:
    created = await _create(service)
    tunnel_id = created.tunnel.id
    serial_1 = await _enroll(session, created.enrollment.enroll_code)

    async def renew(serial: str) -> str:
        renewed = await native.renew_agent(
            session,
            TunnelRenewRequest(tunnel_id=tunnel_id, serial=serial, csr_pem=make_csr()),
        )
        return _serial(renewed.cert_pem)

    serial_2 = await renew(serial_1)
    tunnel = await _reload(session, tunnel_id)
    assert (tunnel.cert_serial, tunnel.previous_cert_serial) == (serial_2, serial_1)

    # The previous certificate still renews, e.g. if the agent lost a response.
    serial_3 = await renew(serial_1)
    tunnel = await _reload(session, tunnel_id)
    assert (tunnel.cert_serial, tunnel.previous_cert_serial) == (serial_3, serial_2)

    # serial_1 is now two renewals old.
    with pytest.raises(native.RevokedCertError):
        await renew(serial_1)


async def test_renew_rejects_unknown_tunnel_and_disabled_tunnel(
    service: TunnelsService, session: AsyncSession
) -> None:
    with pytest.raises(native.RevokedCertError):
        await native.renew_agent(
            session,
            TunnelRenewRequest(
                tunnel_id=uuid.uuid4(), serial="abc", csr_pem=make_csr()
            ),
        )
    created = await _create(service)
    serial = await _enroll(session, created.enrollment.enroll_code)
    tunnel = await service.get_tunnel(created.tunnel.id)
    await service.update_tunnel(tunnel, TunnelUpdate(enabled=False))

    with pytest.raises(native.RevokedCertError):
        await native.renew_agent(
            session,
            TunnelRenewRequest(tunnel_id=tunnel.id, serial=serial, csr_pem=make_csr()),
        )


async def test_reenrolling_revokes_earlier_certificate(
    service: TunnelsService, session: AsyncSession
) -> None:
    created = await _create(service)
    first = await _enroll(session, created.enrollment.enroll_code)
    tunnel = await service.get_tunnel(created.tunnel.id)
    reissued = await service.issue_enroll_code(tunnel)
    await _enroll(session, reissued.enroll_code)

    with pytest.raises(native.RevokedCertError):
        await native.renew_agent(
            session,
            TunnelRenewRequest(tunnel_id=tunnel.id, serial=first, csr_pem=make_csr()),
        )


# --- Policy and status ---


async def test_policy_lists_native_tunnels_only(
    service: TunnelsService,
    session: AsyncSession,
    entitled: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "kubernetes")
    pangolin = await service.create_tunnel(TunnelCreate.model_validate(PANGOLIN_BODY))
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "server")
    created = await _create(service)
    serial = await _enroll(session, created.enrollment.enroll_code)

    policy = await native.get_policy(session)

    assert pangolin.id not in {t.tunnel_id for t in policy.tunnels}
    assert policy.model_dump(mode="json")["tunnels"] == [
        {
            "tunnel_id": str(created.tunnel.id),
            "workspace_id": str(service.workspace_id),
            "enabled": True,
            "allowed_targets": TARGETS,
            "cert_serials": [serial],
        }
    ]
    # The tunnel server compares IDs and serials as lowercase strings.
    [entry] = policy.model_dump(mode="json")["tunnels"]
    for value in (entry["tunnel_id"], entry["workspace_id"], *entry["cert_serials"]):
        assert value == value.lower()

    entitled.return_value = False
    assert (await native.get_policy(session)).tunnels[0].enabled is False


async def test_site_status_follows_latest_report(
    service: TunnelsService, session: AsyncSession
) -> None:
    created = await _create(service)
    tunnel = await service.get_tunnel(created.tunnel.id)
    assert (await service.get_tunnel_status(tunnel)).site_online is False

    now = datetime.now(UTC)
    report = TunnelServerStatusReport.model_validate(
        {
            "server_version": "0.1.0",
            "install_sh_sha256": INSTALL_SH_SHA256,
            "agents": [
                {
                    "tunnel_id": str(tunnel.id),
                    "connected_at": "2026-12-07T12:00:00Z",
                    "remote_addr": "198.51.100.4:51234",
                    "agent_version": "0.1.0",
                }
            ],
        }
    )
    await native.record_status(session, report, now=now)
    status = await service.get_tunnel_status(tunnel)
    assert status.site_online is True
    assert status.gateway_ready is None

    stored = await native.read_server_status(session)
    assert stored is not None
    assert stored.online_tunnel_ids == frozenset({tunnel.id})
    assert stored.site_online(tunnel.id, now=now + timedelta(seconds=44))
    assert not stored.site_online(tunnel.id, now=now + timedelta(seconds=45))

    # A newer report without the agent takes it offline at once and keeps the
    # install script hash it did not repeat.
    await native.record_status(session, TunnelServerStatusReport())
    assert (await service.get_tunnel_status(tunnel)).site_online is False
    stored = await native.read_server_status(session)
    assert stored is not None
    assert stored.install_sh_sha256 == INSTALL_SH_SHA256


# --- Routing ---


async def test_native_route_uses_tunnel_server_and_derived_key(
    service: TunnelsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await _create(service)

    route = await resolve_tunnel_route(
        workspace_id=service.workspace_id,
        organization_id=service.organization_id,
        subject="wf-exec-1",
        name="onprem",
    )

    assert (route.gateway_ip, route.gateway_port) == ("127.0.0.1", 8080)
    token = httpx.URL(route.proxy_url).password
    assert token is not None
    claims = verify_tunnel_token(
        token,
        gateway_key=derive_proxy_token_key(TUNNEL_SERVER_KEY),
        tunnel_id=created.tunnel.id,
        workspace_id=service.workspace_id,
    )
    assert claims.subject == "wf-exec-1"
    assert "wf_exec_id" not in jwt.decode(token, options={"verify_signature": False})
    # Signed with the tunnel server key's derivation, not the service key's.
    with pytest.raises(TunnelTokenError):
        verify_tunnel_token(
            token,
            gateway_key=derive_proxy_token_key(config.TRACECAT__SERVICE_KEY or "x"),
            tunnel_id=created.tunnel.id,
            workspace_id=service.workspace_id,
        )

    monkeypatch.setattr(config, "TRACECAT__TUNNEL_SERVER_KEY", "")
    with pytest.raises(TunnelRouteError, match="TRACECAT__TUNNEL_SERVER_KEY"):
        await resolve_tunnel_route(
            workspace_id=service.workspace_id,
            organization_id=service.organization_id,
            subject="wf-exec-1",
            name="onprem",
        )
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_SERVER_KEY", TUNNEL_SERVER_KEY)

    # Each provider needs its own backend.
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "kubernetes")
    with pytest.raises(TunnelRouteError, match="tunnel server"):
        await resolve_tunnel_route(
            workspace_id=service.workspace_id,
            organization_id=service.organization_id,
            subject="wf-exec-1",
            name="onprem",
        )


async def test_pangolin_route_needs_kubernetes_backend(
    service: TunnelsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "kubernetes")
    tunnel = await service.create_tunnel(TunnelCreate.model_validate(PANGOLIN_BODY))
    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "server")

    with pytest.raises(TunnelRouteError, match="Kubernetes"):
        await resolve_tunnel_route(
            workspace_id=service.workspace_id,
            organization_id=service.organization_id,
            subject="wf-exec-1",
            tunnel_id=tunnel.id,
        )


async def test_deleting_native_tunnel(service: TunnelsService) -> None:
    created = await _create(service)
    tunnel = await service.get_tunnel(created.tunnel.id)

    await service.delete_tunnel(tunnel)

    with pytest.raises(TracecatNotFoundError):
        await service.get_tunnel(created.tunnel.id)


# --- Workspace API over HTTP ---


@dataclass(slots=True)
class _RoleHolder:
    role: Role


@pytest.fixture
def holder(svc_role: Role) -> _RoleHolder:
    return _RoleHolder(svc_role)


@pytest.fixture
async def client(
    use_test_session: AsyncSession, holder: _RoleHolder
) -> AsyncGenerator[httpx.AsyncClient, None]:
    app = FastAPI()
    app.include_router(tunnels_router)
    role_dependency = get_args(WorkspaceActorRouteRole)[1].dependency
    app.dependency_overrides[role_dependency] = lambda: holder.role

    async def _session() -> AsyncGenerator[AsyncSession, None]:
        yield use_test_session

    app.dependency_overrides[get_async_session] = _session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_enroll_code_for_another_workspaces_tunnel_is_not_found(
    client: httpx.AsyncClient,
    holder: _RoleHolder,
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    created = await client.post("/tunnels/native", json=NATIVE_BODY)
    assert created.status_code == 201, created.text
    tunnel_id = created.json()["tunnel"]["id"]

    other = Workspace(name="other-workspace", organization_id=svc_organization.id)
    session.add(other)
    await session.commit()
    holder.role = holder.role.model_copy(update={"workspace_id": other.id})

    response = await client.post(f"/tunnels/{tunnel_id}/enroll-code")
    assert response.status_code == 404


async def test_native_create_conflicts_and_needs_the_server(
    client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await client.post("/tunnels/native", json=NATIVE_BODY)).status_code == 201
    duplicate = await client.post("/tunnels/native", json=NATIVE_BODY)
    assert duplicate.status_code == 409
    await session.rollback()

    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "none")
    unavailable = await client.post(
        "/tunnels/native", json={**NATIVE_BODY, "name": "another"}
    )
    assert unavailable.status_code == 422


async def test_availability_reports_native_provider(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = await client.get("/tunnels/availability")
    assert response.json() == {"available": True, "provider": "native", "reason": None}

    monkeypatch.setattr(config, "TRACECAT__TUNNEL_PUBLIC_HOST", "")
    response = (await client.get("/tunnels/availability")).json()
    assert (response["available"], response["provider"]) == (False, "native")
    assert "TRACECAT__TUNNEL_PUBLIC_HOST" in response["reason"]

    monkeypatch.setattr(config, "TRACECAT__TUNNEL_GATEWAY_BACKEND", "none")
    response = (await client.get("/tunnels/availability")).json()
    assert (response["available"], response["provider"]) == (False, None)
    assert "TRACECAT__TUNNEL_GATEWAY_BACKEND" in response["reason"]


# --- Internal API over HTTP ---


@pytest.fixture
async def server_client(
    use_test_session: AsyncSession,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    app = FastAPI()
    app.include_router(tunnel_server_router)

    async def _session() -> AsyncGenerator[AsyncSession, None]:
        yield use_test_session

    app.dependency_overrides[get_async_session] = _session
    app.dependency_overrides[get_async_session_bypass_rls] = _session
    headers = {TUNNEL_SERVER_KEY_HEADER: TUNNEL_SERVER_KEY}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as c:
        yield c


async def _get_ca_without_tunnel_key(
    client: httpx.AsyncClient, headers: dict[str, str] | None = None
) -> httpx.Response:
    request = client.build_request("GET", "/internal/tunnel-server/ca", headers=headers)
    del request.headers[TUNNEL_SERVER_KEY_HEADER]
    return await client.send(request)


async def test_internal_api_requires_tunnel_server_key(
    server_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "/internal/tunnel-server/ca"
    assert (await server_client.get(url)).status_code == 200

    wrong = {TUNNEL_SERVER_KEY_HEADER: TUNNEL_SERVER_KEY + "x"}
    assert (await server_client.get(url, headers=wrong)).status_code == 403
    assert (await _get_ca_without_tunnel_key(server_client)).status_code == 403

    # The service key and service role no longer open these routes.
    service_role = {
        "x-tracecat-service-key": config.TRACECAT__SERVICE_KEY or "",
        "x-tracecat-role-service-id": "tracecat-api",
    }
    response = await _get_ca_without_tunnel_key(server_client, service_role)
    assert response.status_code == 403

    # An API with no valid key configured refuses every request.
    for configured in ("", TUNNEL_SERVER_KEY[:31]):
        monkeypatch.setattr(config, "TRACECAT__TUNNEL_SERVER_KEY", configured)
        same = {TUNNEL_SERVER_KEY_HEADER: configured}
        assert (await server_client.get(url, headers=same)).status_code == 403


async def test_internal_api_error_bodies_and_status(
    server_client: httpx.AsyncClient, service: TunnelsService
) -> None:
    created = await _create(service)

    response = await server_client.post(
        "/internal/tunnel-server/enroll",
        json={"code": "TT-NOPE", "csr_pem": make_csr()},
    )
    assert (response.status_code, response.json()) == (403, {"detail": "invalid_code"})

    response = await server_client.post(
        "/internal/tunnel-server/renew",
        json={
            "tunnel_id": str(created.tunnel.id),
            "serial": "abc",
            "csr_pem": make_csr(),
        },
    )
    assert (response.status_code, response.json()) == (403, {"detail": "revoked"})

    response = await server_client.post(
        "/internal/tunnel-server/enroll",
        json={"code": created.enrollment.enroll_code, "csr_pem": "garbage"},
    )
    assert (response.status_code, response.json()) == (400, {"detail": "invalid_csr"})

    response = await server_client.post(
        "/internal/tunnel-server/enroll",
        json={"code": created.enrollment.enroll_code, "csr_pem": make_csr()},
    )
    assert response.status_code == 200
    assert set(response.json()) == {"tunnel_id", "cert_pem", "ca_cert_pem", "not_after"}

    long_version = {
        "server_version": "0.1.0",
        "agents": [{"tunnel_id": str(created.tunnel.id), "agent_version": "x" * 1000}],
    }
    response = await server_client.post(
        "/internal/tunnel-server/status", json=long_version
    )
    assert response.status_code == 204

    policy = (await server_client.get("/internal/tunnel-server/policy")).json()
    assert [t["tunnel_id"] for t in policy["tunnels"]] == [str(created.tunnel.id)]
