"""Internal API for the tunnel server.

The tunnel server authenticates with ``TRACECAT__TUNNEL_SERVER_KEY`` in the
``x-tracecat-tunnel-server-key`` header. It has no service key and no service
identity, and these routes accept nothing else. It holds no tenant context: an
enrollment code or a tunnel ID decides which tunnel a request is about, so
these routes read across workspaces with a session that bypasses RLS.
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, status

from tracecat.db.dependencies import AsyncDBSessionBypass
from tracecat.logger import logger
from tracecat_ee.tunnels import native
from tracecat_ee.tunnels.gateways import tunnel_server_key
from tracecat_ee.tunnels.pki import CSRError
from tracecat_ee.tunnels.server_schemas import (
    TunnelAgentCertRead,
    TunnelEnrollRequest,
    TunnelRenewRequest,
    TunnelServerCARead,
    TunnelServerCertRead,
    TunnelServerCertRequest,
    TunnelServerError,
    TunnelServerPolicyRead,
    TunnelServerStatusReport,
)

TUNNEL_SERVER_KEY_HEADER = "x-tracecat-tunnel-server-key"


async def _require_tunnel_server(
    key: str | None = Header(default=None, alias=TUNNEL_SERVER_KEY_HEADER),
) -> None:
    """Accept only requests carrying this installation's tunnel server key.

    Refuses every request while the API has no valid key configured.
    """
    expected = tunnel_server_key()
    if (
        expected is None
        or key is None
        or not hmac.compare_digest(key.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")


router = APIRouter(
    prefix="/internal/tunnel-server",
    tags=["internal-tunnel-server"],
    include_in_schema=False,
    dependencies=[Depends(_require_tunnel_server)],
)


def _invalid_csr(exc: CSRError) -> HTTPException:
    logger.info("Rejected tunnel certificate request", reason=str(exc))
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail=TunnelServerError.INVALID_CSR
    )


@router.get("/ca")
async def get_ca(*, session: AsyncDBSessionBypass) -> TunnelServerCARead:
    """Return the installation's tunnel CA, creating it on first use."""
    return await native.get_ca(session)


@router.post("/server-cert")
async def sign_server_cert(
    *, session: AsyncDBSessionBypass, params: TunnelServerCertRequest
) -> TunnelServerCertRead:
    """Sign the tunnel server's own certificate."""
    try:
        return await native.sign_server_cert(session, params)
    except CSRError as exc:
        raise _invalid_csr(exc) from exc


@router.post("/enroll")
async def enroll(
    *, session: AsyncDBSessionBypass, params: TunnelEnrollRequest
) -> TunnelAgentCertRead:
    """Redeem a one-time enrollment code for an agent certificate."""
    try:
        return await native.enroll_agent(session, params)
    except native.InvalidEnrollCodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=TunnelServerError.INVALID_CODE,
        ) from exc
    except CSRError as exc:
        raise _invalid_csr(exc) from exc


@router.post("/renew")
async def renew(
    *, session: AsyncDBSessionBypass, params: TunnelRenewRequest
) -> TunnelAgentCertRead:
    """Renew an agent certificate the agent already holds."""
    try:
        return await native.renew_agent(session, params)
    except native.RevokedCertError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=TunnelServerError.REVOKED
        ) from exc
    except CSRError as exc:
        raise _invalid_csr(exc) from exc


@router.get("/policy")
async def get_policy(*, session: AsyncDBSessionBypass) -> TunnelServerPolicyRead:
    """Return every native tunnel. The tunnel server polls this."""
    return await native.get_policy(session)


@router.post("/status", status_code=status.HTTP_204_NO_CONTENT)
async def report_status(
    *, session: AsyncDBSessionBypass, report: TunnelServerStatusReport
) -> None:
    """Record which agents are connected to the tunnel server."""
    await native.record_status(session, report)
