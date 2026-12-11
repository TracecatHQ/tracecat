"""ECDSA (P-256) signing key derivation and JWT operations for the internal OIDC issuer.

Uses ES256 (ECDSA with P-256 / SHA-256) for compatibility with FastMCP's
JWTVerifier which does not support EdDSA.
"""

from __future__ import annotations

from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey

from tracecat.auth.signing_keys import SigningKey, load_signing_key

_HKDF_SALT = b"tracecat-mcp-oidc-issuer-v1"
_HKDF_INFO = b"ec-p256-signing-key"
_ALGORITHM = "ES256"


def _signing_key() -> SigningKey:
    return load_signing_key(salt=_HKDF_SALT, info=_HKDF_INFO)


def get_signing_key() -> EllipticCurvePrivateKey:
    """Return the ECDSA P-256 private key derived from ``USER_AUTH_SECRET``.

    The key is deterministic: the same secret always produces the same
    keypair, so all replicas share one signing identity without key
    distribution.
    """
    return _signing_key().private_key


def get_public_jwk() -> dict[str, str]:
    """Return the ECDSA P-256 public key as a JWK dict.

    Suitable for inclusion in a JWKS ``keys`` array.
    """
    return _signing_key().public_jwk


def mint_jwt(claims: dict[str, Any]) -> str:
    """Sign a JWT with the internal issuer's ECDSA P-256 key.

    Args:
        claims: The JWT payload claims.

    Returns:
        The compact JWS string.
    """
    return _signing_key().sign(claims)


def verify_jwt(
    token: str,
    *,
    audience: str | None = None,
    issuer: str | None = None,
) -> dict[str, Any]:
    """Verify and decode a JWT signed by the internal issuer.

    Args:
        token: The compact JWS string.
        audience: Expected ``aud`` claim value. Skipped if ``None``.
        issuer: Expected ``iss`` claim value. Skipped if ``None``.

    Returns:
        The decoded payload claims.

    Raises:
        jwt.InvalidTokenError: On any verification failure.
    """
    public_key = get_signing_key().public_key()
    options: dict[str, bool] = {}
    kwargs: dict[str, Any] = {
        "algorithms": [_ALGORITHM],
        "options": options,
    }
    if audience is not None:
        kwargs["audience"] = audience
    else:
        options["verify_aud"] = False
    if issuer is not None:
        kwargs["issuer"] = issuer
    return jwt.decode(token, key=public_key, **kwargs)
