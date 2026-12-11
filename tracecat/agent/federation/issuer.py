"""OIDC issuer whose JWTs model providers exchange for short-lived credentials.

Separate from the MCP issuer: its own key and ``iss``, so provider trust
rules never accept MCP user tokens and MCP never accepts provider assertions.
"""

from __future__ import annotations

import time
import uuid
from typing import NotRequired, TypedDict

from tracecat.auth.signing_keys import (
    AnySigningKey,
    SigningAlgorithm,
    load_rsa_signing_key,
    load_signing_key,
)
from tracecat.config import TRACECAT__PUBLIC_API_URL
from tracecat.identifiers import OrganizationID, WorkspaceID

ISSUER_PATH_PREFIX = "/oauth/llm-federation"
ASSERTION_LIFETIME_SECONDS = 5 * 60
_HKDF_SALT = b"tracecat-llm-federation-issuer-v1"
_HKDF_INFO = b"ec-p256-signing-key"
_RSA_HKDF_INFO = b"rsa-2048-signing-key"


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


def get_signing_key(algorithm: SigningAlgorithm = "ES256") -> AnySigningKey:
    """Return this issuer's key for ``algorithm``, derived from ``USER_AUTH_SECRET``."""
    if algorithm == "RS256":
        return load_rsa_signing_key(salt=_HKDF_SALT, info=_RSA_HKDF_INFO)
    return load_signing_key(salt=_HKDF_SALT, info=_HKDF_INFO)


def get_signing_keys() -> tuple[AnySigningKey, AnySigningKey]:
    """Return all public signing keys published by this issuer."""
    return (get_signing_key("ES256"), get_signing_key("RS256"))


def build_subject(organization_id: OrganizationID) -> str:
    """Return the ``sub`` a provider trust rule matches on.

    Only org credentials federate, so the org is the trust boundary; per
    workspace access is enforced by Tracecat's model access controls.
    """
    return f"organization:{organization_id}"


def mint_assertion(
    *,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID | None,
    audience: str,
    algorithm: SigningAlgorithm = "ES256",
) -> str:
    """Mint a short-lived JWT with a fresh ``jti``; ``workspace_id`` is informational."""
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
    return get_signing_key(algorithm).sign(claims)
