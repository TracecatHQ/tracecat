"""Deterministic ES256 signing keys derived from ``USER_AUTH_SECRET``.

Each issuer passes its own HKDF salt and info, so issuers never share a key.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any

import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ec import (
    SECP256R1,
    EllipticCurvePrivateKey,
    EllipticCurvePublicKey,
    derive_private_key,
)
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from tracecat.auth.secrets import get_user_auth_secret

# P-256 curve order
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def derive_p256_signing_key(*, salt: bytes, info: bytes) -> EllipticCurvePrivateKey:
    """Derive a P-256 private key from ``USER_AUTH_SECRET`` via HKDF-SHA256.

    The key is deterministic, so all replicas share one signing identity
    without key distribution.
    """
    raw = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=info,
    ).derive(get_user_auth_secret().encode("utf-8"))
    # Reduce to [1, n-1]
    private_value = (int.from_bytes(raw, "big") % (_P256_ORDER - 1)) + 1
    return derive_private_key(private_value, SECP256R1())


def build_public_jwk(public_key: EllipticCurvePublicKey) -> dict[str, str]:
    """Return a P-256 public key as an ES256 signing JWK.

    The ``kid`` is the RFC 7638 JWK thumbprint.
    """
    numbers = public_key.public_numbers()
    x_value = _base64url_encode(numbers.x.to_bytes(32, "big"))
    y_value = _base64url_encode(numbers.y.to_bytes(32, "big"))
    canonical = f'{{"crv":"P-256","kty":"EC","x":"{x_value}","y":"{y_value}"}}'
    kid = _base64url_encode(hashlib.sha256(canonical.encode("ascii")).digest())
    return {
        "kty": "EC",
        "crv": "P-256",
        "use": "sig",
        "alg": "ES256",
        "kid": kid,
        "x": x_value,
        "y": y_value,
    }


def _base64url_encode(data: bytes) -> str:
    """Base64url-encode without padding (RFC 7515 / RFC 7517)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass(frozen=True, slots=True)
class SigningKey:
    """An issuer's ES256 key with its public JWK."""

    private_key: EllipticCurvePrivateKey
    public_jwk: dict[str, str]

    def sign(self, claims: Mapping[str, Any]) -> str:
        """Sign ``claims`` as a compact ES256 JWS carrying this key's ``kid``."""
        return jwt.encode(
            payload=dict(claims),
            key=self.private_key,
            algorithm="ES256",
            headers={"kid": self.public_jwk["kid"]},
        )


@cache
def load_signing_key(*, salt: bytes, info: bytes) -> SigningKey:
    """Return the cached signing key for one issuer's HKDF salt and info."""
    private_key = derive_p256_signing_key(salt=salt, info=info)
    return SigningKey(private_key, build_public_jwk(private_key.public_key()))
