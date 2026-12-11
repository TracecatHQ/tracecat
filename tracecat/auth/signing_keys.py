"""Deterministic ES256 and RS256 signing keys derived from ``USER_AUTH_SECRET``.

Each issuer passes its own HKDF salt and info, so issuers never share a key.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ec import (
    SECP256R1,
    EllipticCurvePrivateKey,
    EllipticCurvePublicKey,
    derive_private_key,
)
from cryptography.hazmat.primitives.asymmetric.rsa import (
    RSAPrivateKey,
    RSAPrivateNumbers,
    RSAPublicKey,
    RSAPublicNumbers,
    rsa_crt_dmp1,
    rsa_crt_dmq1,
    rsa_crt_iqmp,
)
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from tracecat.auth.secrets import get_user_auth_secret

type SigningAlgorithm = Literal["ES256", "RS256"]

# P-256 curve order
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_RSA_PUBLIC_EXPONENT = 65537
_RSA_PRIME_BITS = 1024
_RSA_PRIME_BYTES = _RSA_PRIME_BITS // 8
# Full candidate width plus 64 extra bits keeps modulo bias below 2^-64.
_RSA_WITNESS_BYTES = _RSA_PRIME_BYTES + 8
# FIPS 186-4 minimum distance |p - q| > 2^(nlen/2 - 100) for 2048-bit RSA.
_RSA_MIN_PRIME_DIFF = 1 << (_RSA_PRIME_BITS - 100)
_SMALL_ODD_PRIMES: tuple[int, ...] = tuple(
    n for n in range(3, 4096, 2) if all(n % d for d in range(3, int(n**0.5) + 1, 2))
)


def _derive_p256_from_secret(
    secret: str, *, salt: bytes, info: bytes
) -> EllipticCurvePrivateKey:
    raw = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=info,
    ).derive(secret.encode("utf-8"))
    # Reduce to [1, n-1]
    private_value = (int.from_bytes(raw, "big") % (_P256_ORDER - 1)) + 1
    return derive_private_key(private_value, SECP256R1())


def derive_p256_signing_key(*, salt: bytes, info: bytes) -> EllipticCurvePrivateKey:
    """Derive a P-256 private key from ``USER_AUTH_SECRET`` via HKDF-SHA256.

    The key is deterministic, so all replicas share one signing identity
    without key distribution.
    """
    return _derive_p256_from_secret(get_user_auth_secret(), salt=salt, info=info)


def _is_probable_prime(candidate: int, seed: bytes, *, rounds: int = 40) -> bool:
    """Deterministic Miller-Rabin primality test seeded from HKDF output."""
    for prime in _SMALL_ODD_PRIMES:
        if candidate % prime == 0:
            return candidate == prime
    d = candidate - 1
    s = (d & -d).bit_length() - 1
    d >>= s
    # Fast base-2 screen rejects almost all composites before deriving witnesses.
    x = pow(2, d, candidate)
    if x != 1 and x != candidate - 1:
        for _ in range(s - 1):
            x = pow(x, 2, candidate)
            if x == candidate - 1:
                break
        else:
            return False
    witness_bytes = hashlib.shake_256(
        seed + candidate.to_bytes(_RSA_PRIME_BYTES, "big")
    ).digest(rounds * _RSA_WITNESS_BYTES)
    for idx in range(rounds):
        start = idx * _RSA_WITNESS_BYTES
        base = 2 + (
            int.from_bytes(witness_bytes[start : start + _RSA_WITNESS_BYTES], "big")
            % (candidate - 3)
        )
        x = pow(base, d, candidate)
        if x == 1 or x == candidate - 1:
            continue
        for _ in range(s - 1):
            x = pow(x, 2, candidate)
            if x == candidate - 1:
                break
        else:
            return False
    return True


def _derive_rsa2048_from_secret(
    secret: str, *, salt: bytes, info: bytes
) -> RSAPrivateKey:
    seed = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=info,
    ).derive(secret.encode("utf-8"))
    primes: list[int] = []
    counter = 0
    while len(primes) < 2:
        raw = hashlib.shake_256(seed + counter.to_bytes(4, "big")).digest(
            _RSA_PRIME_BYTES
        )
        counter += 1
        # Top two bits set guarantee p * q is always 2048 bits; low bit keeps odd.
        candidate = int.from_bytes(raw, "big") | (0b11 << (_RSA_PRIME_BITS - 2)) | 1
        if (candidate - 1) % _RSA_PUBLIC_EXPONENT == 0:
            continue
        if primes and abs(candidate - primes[0]) <= _RSA_MIN_PRIME_DIFF:
            continue
        if _is_probable_prime(candidate, seed):
            primes.append(candidate)
    p, q = primes
    if p < q:
        p, q = q, p
    n = p * q
    d = pow(_RSA_PUBLIC_EXPONENT, -1, (p - 1) * (q - 1))
    return RSAPrivateNumbers(
        p=p,
        q=q,
        d=d,
        dmp1=rsa_crt_dmp1(d, p),
        dmq1=rsa_crt_dmq1(d, q),
        iqmp=rsa_crt_iqmp(p, q),
        public_numbers=RSAPublicNumbers(e=_RSA_PUBLIC_EXPONENT, n=n),
    ).private_key()


def derive_rsa2048_signing_key(*, salt: bytes, info: bytes) -> RSAPrivateKey:
    """Derive a deterministic 2048-bit RSA private key from ``USER_AUTH_SECRET``."""
    return _derive_rsa2048_from_secret(get_user_auth_secret(), salt=salt, info=info)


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


def build_rsa_public_jwk(public_key: RSAPublicKey) -> dict[str, str]:
    """Return an RSA public key as an RS256 signing JWK.

    The ``kid`` is the RFC 7638 JWK thumbprint.
    """
    numbers = public_key.public_numbers()
    n_bytes = numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")
    e_bytes = numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")
    n_value = _base64url_encode(n_bytes)
    e_value = _base64url_encode(e_bytes)
    canonical = f'{{"e":"{e_value}","kty":"RSA","n":"{n_value}"}}'
    kid = _base64url_encode(hashlib.sha256(canonical.encode("ascii")).digest())
    return {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": kid,
        "n": n_value,
        "e": e_value,
    }


def _base64url_encode(data: bytes) -> str:
    """Base64url-encode without padding (RFC 7515 / RFC 7517)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass(frozen=True, slots=True)
class SigningKey[K: (EllipticCurvePrivateKey, RSAPrivateKey)]:
    """An issuer's signing key with its public JWK."""

    private_key: K
    public_jwk: dict[str, str]
    algorithm: SigningAlgorithm = "ES256"

    def sign(self, claims: Mapping[str, Any]) -> str:
        """Sign ``claims`` as a compact JWS carrying this key's ``kid``."""
        return jwt.encode(
            payload=dict(claims),
            key=self.private_key,
            algorithm=self.algorithm,
            headers={"kid": self.public_jwk["kid"]},
        )


type AnySigningKey = SigningKey[EllipticCurvePrivateKey] | SigningKey[RSAPrivateKey]


@lru_cache(maxsize=8)
def _cached_signing_key(
    secret: str, salt: bytes, info: bytes
) -> SigningKey[EllipticCurvePrivateKey]:
    private_key = _derive_p256_from_secret(secret, salt=salt, info=info)
    return SigningKey(
        private_key, build_public_jwk(private_key.public_key()), algorithm="ES256"
    )


def load_signing_key(
    *, salt: bytes, info: bytes
) -> SigningKey[EllipticCurvePrivateKey]:
    """Return the cached ES256 signing key for one issuer's HKDF salt and info."""
    return _cached_signing_key(get_user_auth_secret(), salt, info)


@lru_cache(maxsize=8)
def _cached_rsa_signing_key(
    secret: str, salt: bytes, info: bytes
) -> SigningKey[RSAPrivateKey]:
    private_key = _derive_rsa2048_from_secret(secret, salt=salt, info=info)
    return SigningKey(
        private_key, build_rsa_public_jwk(private_key.public_key()), algorithm="RS256"
    )


def load_rsa_signing_key(*, salt: bytes, info: bytes) -> SigningKey[RSAPrivateKey]:
    """Return the cached RS256 signing key for one issuer's HKDF salt and info."""
    return _cached_rsa_signing_key(get_user_auth_secret(), salt, info)


def clear_signing_key_caches() -> None:
    """Clear cached signing keys for all algorithms."""
    _cached_signing_key.cache_clear()
    _cached_rsa_signing_key.cache_clear()
