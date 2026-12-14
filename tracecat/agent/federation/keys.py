"""DB-backed encrypted RS256 signing keys for LLM workload identity federation.

Keys live in ``llm_federation_signing_key`` with their private key encrypted
under ``TRACECAT__DB_ENCRYPTION_KEY``. First boot creates one active key under
a transaction-scoped PostgreSQL advisory lock so concurrent API replicas agree
on a single key. Active signing keys and public JWKS use separate 60s
in-process caches with single-flight refresh, and RSA decryption runs off the
event loop so cache expiry never stalls requests or stampedes.

Operator rotation with overlap::

    python -m tracecat.agent.federation.keys status
    python -m tracecat.agent.federation.keys stage
    # Wait for pods' caches (60s) and provider JWKS caches (and have orgs that
    # used Copy JWKS paste the updated key set) before promoting.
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
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final
from weakref import WeakKeyDictionary

import jwt
from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock
from tracecat.db.models import LLMFederationSigningKey
from tracecat.logger import logger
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
    """An active or staged RS256 signing key loaded into memory."""

    kid: str
    private_key: RSAPrivateKey
    public_jwk: dict[str, str]
    status: SigningKeyStatus

    def sign(self, claims: Mapping[str, Any]) -> str:
        """Sign ``claims`` as a compact RS256 JWS carrying this key's ``kid``."""
        return jwt.encode(
            payload=dict(claims),
            key=self.private_key,
            algorithm=SIGNING_ALGORITHM,
            headers={"kid": self.kid},
        )


@dataclass(frozen=True, slots=True)
class _ActiveKeyCacheEntry:
    key: SigningKey
    expires_at: float


@dataclass(frozen=True, slots=True)
class _JwksCacheEntry:
    keys: tuple[dict[str, str], ...]
    expires_at: float


_cached_active_key: _ActiveKeyCacheEntry | None = None
_cached_jwks: _JwksCacheEntry | None = None
_inflight_active_key: WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Task[SigningKey]
] = WeakKeyDictionary()
_inflight_jwks: WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Task[tuple[dict[str, str], ...]]
] = WeakKeyDictionary()


def clear_signing_key_cache() -> None:
    """Drop in-process key caches so the next read queries Postgres."""
    global _cached_active_key, _cached_jwks
    _cached_active_key = None
    _cached_jwks = None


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


def _decrypt_private_key(kid: str, encrypted_private_key: bytes) -> RSAPrivateKey:
    try:
        pem_bytes = decrypt_value(
            encrypted_private_key,
            key=get_db_encryption_key(),
        )
        loaded = serialization.load_pem_private_key(pem_bytes, password=None)
    except (InvalidToken, ValueError, TypeError) as exc:
        raise FederationSigningKeyError(
            f"Failed to decrypt LLM federation signing key {kid}."
        ) from exc
    if not isinstance(loaded, RSAPrivateKey):
        raise FederationSigningKeyError(
            f"Expected RSAPrivateKey for signing key {kid}, got {type(loaded).__name__}."
        )
    return loaded


async def _load_signing_key_from_row(row: LLMFederationSigningKey) -> SigningKey:
    if row.encrypted_private_key is None or row.public_jwk is None:
        raise FederationSigningKeyError(
            f"LLM federation signing key {row.kid} is missing key material."
        )
    private_key = await asyncio.to_thread(
        _decrypt_private_key, row.kid, row.encrypted_private_key
    )
    return SigningKey(
        kid=row.kid,
        private_key=private_key,
        public_jwk=dict(row.public_jwk),
        status=SigningKeyStatus(row.status),
    )


async def _query_active_row(
    session: AsyncSession,
) -> LLMFederationSigningKey | None:
    return (
        await session.execute(
            select(LLMFederationSigningKey).where(
                LLMFederationSigningKey.status == SigningKeyStatus.ACTIVE.value,
            )
        )
    ).scalar_one_or_none()


async def _query_published_jwks(
    session: AsyncSession,
) -> tuple[dict[str, str], ...] | None:
    rows = (
        await session.execute(
            select(
                LLMFederationSigningKey.status,
                LLMFederationSigningKey.public_jwk,
            )
            .where(
                LLMFederationSigningKey.status.in_(_PUBLISHED_STATUS_VALUES),
                LLMFederationSigningKey.public_jwk.is_not(None),
            )
            .order_by(
                LLMFederationSigningKey.created_at.asc(),
                LLMFederationSigningKey.kid.asc(),
            )
        )
    ).all()
    active_jwk = next(
        (
            jwk
            for status, jwk in rows
            if status == SigningKeyStatus.ACTIVE.value and jwk is not None
        ),
        None,
    )
    if active_jwk is None:
        return None
    others = [
        dict(jwk)
        for status, jwk in rows
        if status != SigningKeyStatus.ACTIVE.value and jwk is not None
    ]
    return (dict(active_jwk), *others)


async def _create_initial_signing_key_locked() -> SigningKey:
    """Create the initial active signing key in a short locked transaction."""
    async with get_async_session_bypass_rls_context_manager() as writer:
        await pg_advisory_xact_lock(writer, _SIGNING_KEY_LOCK_KEY)
        if (existing := await _query_active_row(writer)) is not None:
            return await _load_signing_key_from_row(existing)
        private_key, public_jwk, pem_bytes = await asyncio.to_thread(
            _generate_rsa_keypair
        )
        row = LLMFederationSigningKey(
            id=uuid.uuid4(),
            kid=public_jwk["kid"],
            public_jwk=public_jwk,
            encrypted_private_key=encrypt_value(pem_bytes, key=get_db_encryption_key()),
            status=SigningKeyStatus.ACTIVE.value,
            activated_at=datetime.now(UTC),
        )
        writer.add(row)
        await writer.commit()
        return SigningKey(
            kid=row.kid,
            private_key=private_key,
            public_jwk=dict(public_jwk),
            status=SigningKeyStatus.ACTIVE,
        )


def _release_inflight[T](
    inflight: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Task[T]],
    loop: asyncio.AbstractEventLoop,
    task: asyncio.Task[T],
) -> None:
    if inflight.get(loop) is task:
        inflight.pop(loop, None)
    if not task.cancelled():
        task.exception()


async def _coalesce_per_loop[T](
    inflight: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Task[T]],
    factory: Callable[[], Coroutine[Any, Any, T]],
) -> T:
    loop = asyncio.get_running_loop()
    task = inflight.get(loop)
    if task is None or task.done():
        task = loop.create_task(factory())
        inflight[loop] = task
        task.add_done_callback(
            lambda done, current_loop=loop: _release_inflight(
                inflight, current_loop, done
            )
        )
    return await asyncio.shield(task)


async def _refresh_active_signing_key() -> SigningKey:
    global _cached_active_key
    async with get_async_session_bypass_rls_context_manager() as reader:
        row = await _query_active_row(reader)
    key = (
        await _load_signing_key_from_row(row)
        if row is not None
        else await _create_initial_signing_key_locked()
    )
    _cached_active_key = _ActiveKeyCacheEntry(
        key=key,
        expires_at=time.monotonic() + _CACHE_TTL_SECONDS,
    )
    return key


async def _refresh_published_jwks() -> tuple[dict[str, str], ...]:
    global _cached_jwks
    async with get_async_session_bypass_rls_context_manager() as reader:
        published = await _query_published_jwks(reader)
    if published is None:
        await _create_initial_signing_key_locked()
        async with get_async_session_bypass_rls_context_manager() as reader:
            published = await _query_published_jwks(reader)
        if published is None:
            raise FederationSigningKeyError(
                "LLM federation signing key was not found after initialization."
            )
    _cached_jwks = _JwksCacheEntry(
        keys=published,
        expires_at=time.monotonic() + _CACHE_TTL_SECONDS,
    )
    return published


async def get_active_signing_key() -> SigningKey:
    """Return the cached active RS256 signing key, refreshing off-loop on expiry."""
    if (
        _cached_active_key is not None
        and time.monotonic() < _cached_active_key.expires_at
    ):
        return _cached_active_key.key
    return await _coalesce_per_loop(_inflight_active_key, _refresh_active_signing_key)


async def get_published_jwks() -> tuple[dict[str, str], ...]:
    """Return every published JWK (active, staged, retiring) without private-key decryption."""
    if _cached_jwks is not None and time.monotonic() < _cached_jwks.expires_at:
        return _cached_jwks.keys
    return await _coalesce_per_loop(_inflight_jwks, _refresh_published_jwks)


async def warm_signing_key_on_startup() -> bool:
    """Best-effort startup warm so corrupt keys never crash-loop the API."""
    try:
        await get_active_signing_key()
        await get_published_jwks()
    except FederationSigningKeyError:
        logger.exception(
            "Failed to load LLM federation signing key on startup; "
            "federated credential exchanges will fail until repaired"
        )
        return False
    return True


async def stage_signing_key(session: AsyncSession) -> SigningKey:
    """Insert a new ``staged`` RS256 key so providers cache it before cutover.

    Caller owns the transaction commit.
    """
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    existing_staged = (
        await session.execute(
            select(LLMFederationSigningKey.kid).where(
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
        public_jwk=public_jwk,
        encrypted_private_key=encrypt_value(pem_bytes, key=get_db_encryption_key()),
        status=SigningKeyStatus.STAGED.value,
    )
    session.add(row)
    await session.flush()
    return SigningKey(
        kid=row.kid,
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
    return await _load_signing_key_from_row(staged_row)


async def retire_signing_key(
    session: AsyncSession, *, kid: str | None = None
) -> list[str]:
    """Retire ``retiring`` key(s), clearing their encrypted private key and public JWK.

    Caller owns the transaction commit.
    """
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    stmt = select(LLMFederationSigningKey).where(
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
        row.encrypted_private_key = None
        row.public_jwk = None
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
            print(f"{row.status:9s} {row.kid}")
        return

    async with get_async_session_bypass_rls_context_manager() as session:
        if command == "stage":
            key = await stage_signing_key(session)
            await session.commit()
            print(f"staged {key.kid}")
        elif command == "promote":
            key = await promote_staged_signing_key(session)
            await session.commit()
            print(f"active {key.kid}")
        elif command == "retire":
            retired = await retire_signing_key(session, kid=kid)
            await session.commit()
            print(f"retired {', '.join(retired) if retired else 'none'}")
    clear_signing_key_cache()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Rotate LLM workload identity RS256 signing keys (stage -> promote -> retire). "
            "Orgs that pasted a key set with Copy JWKS must paste the updated JWKS after "
            "stage and before promote."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="List persisted signing keys and their status.")
    sub.add_parser("stage", help="Generate and publish a staged replacement key.")
    sub.add_parser(
        "promote", help="Promote the staged key to active (prior -> retiring)."
    )
    retire_parser = sub.add_parser(
        "retire", help="Retire retiring key(s) and erase their stored key material."
    )
    retire_parser.add_argument("--kid", default=None, help="Specific retiring kid.")
    args = parser.parse_args()
    kid: str | None = args.kid if args.command == "retire" else None
    asyncio.run(_run_cli(args.command, kid=kid))


if __name__ == "__main__":
    main()
