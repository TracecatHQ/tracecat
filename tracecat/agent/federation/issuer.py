"""OIDC issuer whose JWTs model providers exchange for short-lived credentials.

Separate from the MCP issuer: its own DB-backed RS256 key and ``iss``, so
provider trust rules never accept MCP user tokens and MCP never accepts
provider assertions.
"""

from __future__ import annotations

import time
import uuid
from typing import NotRequired, TypedDict

from tracecat.agent.federation.keys import (
    ensure_signing_key,
    get_active_signing_key,
    get_published_jwks,
)
from tracecat.config import TRACECAT__PUBLIC_API_URL
from tracecat.identifiers import OrganizationID, WorkspaceID

ISSUER_PATH_PREFIX = "/oauth/llm-federation"
ASSERTION_LIFETIME_SECONDS = 5 * 60

__all__ = [
    "ASSERTION_LIFETIME_SECONDS",
    "ISSUER_PATH_PREFIX",
    "AssertionClaims",
    "build_subject",
    "ensure_signing_key",
    "get_active_signing_key",
    "get_issuer_url",
    "get_published_jwks",
    "mint_assertion",
]


class AssertionClaims(TypedDict):
    iss: str
    sub: str
    aud: str
    iat: int
    nbf: int
    exp: int
    jti: str
    organization_id: str
    workspace_id: NotRequired[str]


def get_issuer_url() -> str:
    """Return the public issuer URL that providers trust."""
    return f"{TRACECAT__PUBLIC_API_URL.rstrip('/')}{ISSUER_PATH_PREFIX}"


def build_subject(organization_id: OrganizationID) -> str:
    """Return the ``sub`` a provider trust rule matches on.

    Only org credentials federate, so the org is the trust boundary; per
    workspace access is enforced by Tracecat's model access controls.
    """
    return f"organization:{organization_id}"


async def mint_assertion(
    *,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID | None,
    audience: str,
) -> str:
    """Mint a short-lived RS256 JWT with a fresh ``jti``; ``workspace_id`` is informational."""
    now = int(time.time())
    claims: AssertionClaims = {
        "iss": get_issuer_url(),
        "sub": build_subject(organization_id),
        "aud": audience,
        "iat": now,
        "nbf": now,
        "exp": now + ASSERTION_LIFETIME_SECONDS,
        "jti": uuid.uuid4().hex,
        "organization_id": str(organization_id),
    }
    if workspace_id is not None:
        claims["workspace_id"] = str(workspace_id)
    signing_key = await get_active_signing_key()
    return signing_key.sign(claims)
