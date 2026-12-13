"""DB-backed encrypted RSA signing keys for LLM workload identity federation.

Keys live in ``llm_federation_signing_key`` with their private key encrypted
under ``TRACECAT__DB_ENCRYPTION_KEY``. First boot creates one active key under
a transaction-scoped PostgreSQL advisory lock so concurrent API replicas agree
on a single key. Reads hit a short in-process TTL cache so requests never
generate keys or query the database on every assertion.

Operator rotation with overlap::

    python -m tracecat.agent.federation.keys status
    python -m tracecat.agent.federation.keys stage
    # Wait for pods' caches (60s) and provider JWKS caches to pick up the staged key.
    python -m tracecat.agent.federation.keys promote
    # Wait past assertion lifetime (5m) and provider JWKS caches.
    python -m tracecat.agent.federation.keys retire
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.secrets import get_db_encryption_key
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock
from tracecat.db.models import LLMFederationSigningKey
from tracecat.secrets.encryption import decrypt_value, encrypt_value

SIGNING_ALGORITHM: Final[str] = "RS256"
_RSA_KEY_BITS: Final[int] = 2048
_RSA_PUBLIC_EXPONENT: Final[int] = 65537
_CACHE_TTL_SECONDS: Final[float] = 60.0
_SIGNING_KEY_LOCK_KEY: Final[int] = derive_lock_key_from_parts(
    "tracecat.llm_federation.signing_key"
)


class SigningKeyStatus(StrEnum):
    """Lifecycle states enabling zero-downtime key rotation with overlap."""

    STAGED = "staged"
    ACTIVE = "active"
    RETIRING = "retiring"
    RETIRED = "retired"


PUBLISHED_SIGNING_KEY_STATUSES: Final[tuple[SigningKeyStatus, ...]] = (
    SigningKeyStatus.STAGED,
    SigningKeyStatus.ACTIVE,
    SigningKeyStatus.RETIRING,
)
_PUBLISHED_STATUS_VALUES: Final[tuple[str, ...]] = tuple(
    status.value for status in PUBLISHED_SIGNING_KEY_STATUSES
)


@dataclass(frozen=True, slots=True)
class SigningKey:
    """An active or staged RSA signing key loaded into memory."""

    kid: str
    algorithm: str
    private_key: RSAPrivateKey
    public_jwk: dict[str, str]
    status: SigningKeyStatus

    def sign(self, claims: Mapping[str, Any]) -> str:
        """Sign ``claims`` as a compact RS256 JWS carrying this key's ``kid``."""
        return jwt.encode(
            payload=dict(claims),
            key=self.private_key,
            algorithm=self.algorithm,
            headers={"kid": self.kid},
        )


@dataclass(frozen=True, slots=True)
class _KeyringSnapshot:
    active: SigningKey
    published_jwks: tuple[dict[str, str], ...]
    expires_at: float


_cached_snapshot: _KeyringSnapshot | None = None


def clear_signing_key_cache() -> None:
    """Drop the in-process keyring snapshot so the next read queries Postgres."""
    global _cached_snapshot
    _cached_snapshot = None


def _base64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def build_rsa_public_jwk(public_key: RSAPublicKey) -> dict[str, str]:
    """Return an RSA public key as an RS256 signing JWK with RFC 7638 ``kid``."""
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
        "alg": SIGNING_ALGORITHM,
        "kid": kid,
        "n": n_value,
        "e": e_value,
    }


def _generate_rsa_keypair() -> tuple[RSAPrivateKey, dict[str, str], bytes]:
    private_key = rsa.generate_private_key(
        public_exponent=_RSA_PUBLIC_EXPONENT,
        key_size=_RSA_KEY_BITS,
    )
    public_jwk = build_rsa_public_jwk(private_key.public_key())
    pem_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return private_key, public_jwk, pem_bytes


def _decrypt_signing_key(row: LLMFederationSigningKey) -> SigningKey:
    pem_bytes = decrypt_value(
        row.encrypted_private_key,
        key=get_db_encryption_key(),
    )
    loaded = serialization.load_pem_private_key(pem_bytes, password=None)
    if not isinstance(loaded, RSAPrivateKey):
        raise ValueError(
            f"Expected RSAPrivateKey for signing key {row.kid}, got {type(loaded).__name__}"
        )
    return SigningKey(
        kid=row.kid,
        algorithm=row.algorithm,
        private_key=loaded,
        public_jwk=dict(row.public_jwk),
        status=SigningKeyStatus(row.status),
    )


async def _load_snapshot_from_session(
    session: AsyncSession,
) -> _KeyringSnapshot | None:
    rows = (
        (
            await session.execute(
                select(LLMFederationSigningKey)
                .where(
                    LLMFederationSigningKey.algorithm == SIGNING_ALGORITHM,
                    LLMFederationSigningKey.status.in_(_PUBLISHED_STATUS_VALUES),
                )
                .order_by(
                    LLMFederationSigningKey.created_at.asc(),
                    LLMFederationSigningKey.kid.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    active_row = next(
        (row for row in rows if row.status == SigningKeyStatus.ACTIVE.value),
        None,
    )
    if active_row is None:
        return None
    active_key = _decrypt_signing_key(active_row)
    ordered_jwks = tuple(
        dict(row.public_jwk)
        for row in (active_row, *(row for row in rows if row.id != active_row.id))
    )
    return _KeyringSnapshot(
        active=active_key,
        published_jwks=ordered_jwks,
        expires_at=time.monotonic() + _CACHE_TTL_SECONDS,
    )


async def _create_initial_signing_key_locked() -> _KeyringSnapshot:
    """Create the initial active signing key in a short locked transaction."""
    async with get_async_session_bypass_rls_context_manager() as writer:
        await pg_advisory_xact_lock(writer, _SIGNING_KEY_LOCK_KEY)
        if (existing := await _load_snapshot_from_session(writer)) is not None:
            return existing
        private_key, public_jwk, pem_bytes = await asyncio.to_thread(
            _generate_rsa_keypair
        )
        now = datetime.now(UTC)
        row = LLMFederationSigningKey(
            id=uuid.uuid4(),
            kid=public_jwk["kid"],
            algorithm=SIGNING_ALGORITHM,
            public_jwk=public_jwk,
            encrypted_private_key=encrypt_value(pem_bytes, key=get_db_encryption_key()),
            status=SigningKeyStatus.ACTIVE.value,
            activated_at=now,
        )
        writer.add(row)
        await writer.commit()
        if (stored := await _load_snapshot_from_session(writer)) is not None:
            return stored
        active_key = SigningKey(
            kid=row.kid,
            algorithm=row.algorithm,
            private_key=private_key,
            public_jwk=dict(public_jwk),
            status=SigningKeyStatus.ACTIVE,
        )
        return _KeyringSnapshot(
            active=active_key,
            published_jwks=(dict(public_jwk),),
            expires_at=time.monotonic() + _CACHE_TTL_SECONDS,
        )


async def _get_snapshot(*, refresh: bool = False) -> _KeyringSnapshot:
    global _cached_snapshot
    if (
        not refresh
        and _cached_snapshot is not None
        and time.monotonic() < _cached_snapshot.expires_at
    ):
        return _cached_snapshot
    async with get_async_session_bypass_rls_context_manager() as reader:
        snapshot = await _load_snapshot_from_session(reader)
    if snapshot is None:
        snapshot = await _create_initial_signing_key_locked()
    _cached_snapshot = snapshot
    return snapshot


async def ensure_signing_key() -> SigningKey:
    """Ensure an active signing key exists and warm the in-process cache."""
    return (await _get_snapshot()).active


async def get_active_signing_key() -> SigningKey:
    """Return the cached active RS256 signing key."""
    return (await _get_snapshot()).active


async def get_published_jwks() -> tuple[dict[str, str], ...]:
    """Return every JWK currently published (active, staged, and retiring)."""
    return (await _get_snapshot()).published_jwks


async def stage_signing_key(session: AsyncSession) -> SigningKey:
    """Insert a new ``staged`` RS256 key so providers cache it before cutover.

    Caller owns the transaction commit.
    """
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    existing_staged = (
        await session.execute(
            select(LLMFederationSigningKey.kid).where(
                LLMFederationSigningKey.algorithm == SIGNING_ALGORITHM,
                LLMFederationSigningKey.status == SigningKeyStatus.STAGED.value,
            )
        )
    ).scalar_one_or_none()
    if existing_staged is not None:
        raise ValueError(
            f"A staged signing key already exists ({existing_staged}); promote it first."
        )
    private_key, public_jwk, pem_bytes = await asyncio.to_thread(_generate_rsa_keypair)
    row = LLMFederationSigningKey(
        id=uuid.uuid4(),
        kid=public_jwk["kid"],
        algorithm=SIGNING_ALGORITHM,
        public_jwk=public_jwk,
        encrypted_private_key=encrypt_value(pem_bytes, key=get_db_encryption_key()),
        status=SigningKeyStatus.STAGED.value,
    )
    session.add(row)
    await session.flush()
    return SigningKey(
        kid=row.kid,
        algorithm=row.algorithm,
        private_key=private_key,
        public_jwk=dict(public_jwk),
        status=SigningKeyStatus.STAGED,
    )


async def promote_staged_signing_key(session: AsyncSession) -> SigningKey:
    """Promote the staged key to ``active`` and move the prior active key to ``retiring``.

    Caller owns the transaction commit.
    """
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    staged_row = (
        await session.execute(
            select(LLMFederationSigningKey)
            .where(
                LLMFederationSigningKey.algorithm == SIGNING_ALGORITHM,
                LLMFederationSigningKey.status == SigningKeyStatus.STAGED.value,
            )
            .order_by(LLMFederationSigningKey.created_at.asc())
        )
    ).scalar_one_or_none()
    if staged_row is None:
        raise ValueError("No staged signing key to promote; stage one first.")
    active_rows = (
        (
            await session.execute(
                select(LLMFederationSigningKey).where(
                    LLMFederationSigningKey.algorithm == SIGNING_ALGORITHM,
                    LLMFederationSigningKey.status == SigningKeyStatus.ACTIVE.value,
                )
            )
        )
        .scalars()
        .all()
    )
    for active_row in active_rows:
        active_row.status = SigningKeyStatus.RETIRING.value
    # Flush before activating so the partial unique active index stays satisfied.
    await session.flush()

    staged_row.status = SigningKeyStatus.ACTIVE.value
    staged_row.activated_at = datetime.now(UTC)
    await session.flush()
    return _decrypt_signing_key(staged_row)


async def retire_signing_key(
    session: AsyncSession, *, kid: str | None = None
) -> list[str]:
    """Move ``retiring`` key(s) to ``retired`` so they leave the published JWKS.

    Caller owns the transaction commit.
    """
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    stmt = select(LLMFederationSigningKey).where(
        LLMFederationSigningKey.algorithm == SIGNING_ALGORITHM,
        LLMFederationSigningKey.status == SigningKeyStatus.RETIRING.value,
    )
    if kid is not None:
        stmt = stmt.where(LLMFederationSigningKey.kid == kid)
    rows = (await session.execute(stmt)).scalars().all()
    if kid is not None and not rows:
        raise ValueError(f"No retiring signing key found with kid {kid!r}.")
    now = datetime.now(UTC)
    retired_kids: list[str] = []
    for row in rows:
        row.status = SigningKeyStatus.RETIRED.value
        row.retired_at = now
        retired_kids.append(row.kid)
    await session.flush()
    return retired_kids


async def _run_cli(command: str, *, kid: str | None = None) -> None:
    if command == "status":
        async with get_async_session_bypass_rls_context_manager() as session:
            rows = (
                (
                    await session.execute(
                        select(LLMFederationSigningKey).order_by(
                            LLMFederationSigningKey.created_at.asc()
                        )
                    )
                )
                .scalars()
                .all()
            )
        for row in rows:
            print(f"{row.status:9s} {row.algorithm} {row.kid}")
        return

    async with get_async_session_bypass_rls_context_manager() as session:
        if command == "stage":
            key = await stage_signing_key(session)
            await session.commit()
            print(f"staged {key.algorithm} {key.kid}")
        elif command == "promote":
            key = await promote_staged_signing_key(session)
            await session.commit()
            print(f"active {key.algorithm} {key.kid}")
        elif command == "retire":
            retired = await retire_signing_key(session, kid=kid)
            await session.commit()
            print(f"retired {', '.join(retired) if retired else 'none'}")
    clear_signing_key_cache()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Manage LLM workload identity federation signing keys."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="List persisted signing keys and their status.")
    sub.add_parser("stage", help="Generate and publish a staged replacement key.")
    sub.add_parser(
        "promote", help="Promote the staged key to active (prior -> retiring)."
    )
    retire_parser = sub.add_parser(
        "retire", help="Retire retiring key(s) so they leave the JWKS."
    )
    retire_parser.add_argument("--kid", default=None, help="Specific retiring kid.")
    args = parser.parse_args()
    kid: str | None = args.kid if args.command == "retire" else None
    asyncio.run(_run_cli(args.command, kid=kid))


if __name__ == "__main__":
    main()
