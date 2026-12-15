"""Storage, lifecycle state changes, and caching for workload identity RS256 keys."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

import jwt
from async_lru import alru_cache
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.agent.federation.keyring import (
    DB_FALLBACK_KEY_ID,
    MAC_ENVELOPE_PREFIX,
    WRAP_ENVELOPE_PREFIX,
    FederationWrappingKeyring,
    compute_row_mac,
    is_row_authentic,
    is_valid_public_jwk,
    parse_envelope,
    require_authentic_row,
    resolve_wrapping_keyring,
    unwrap_private_key_pem,
    wrap_private_key,
)
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock
from tracecat.db.models import WorkloadIdentitySigningKey
from tracecat.logger import logger

SIGNING_ALGORITHM: Final[str] = "RS256"
_RSA_KEY_BITS: Final[int] = 2048
_RSA_PUBLIC_EXPONENT: Final[int] = 65537
_CACHE_TTL_SECONDS: Final[float] = 60.0
# Immutable once deployed: changing this changes the PostgreSQL advisory lock id.
_SIGNING_KEY_LOCK_KEY: Final[int] = derive_lock_key_from_parts(
    "tracecat.workload_identity.signing_key"
)


class SigningKeyStatus(StrEnum):
    """Lifecycle states enabling zero-downtime key rotation with overlap."""

    STAGED = "staged"
    ACTIVE = "active"
    RETIRING = "retiring"
    RETIRED = "retired"


@dataclass(frozen=True, slots=True)
class SigningKey:
    """An active or staged RS256 signing key loaded into memory."""

    kid: str
    private_key: RSAPrivateKey
    public_jwk: dict[str, str]

    def sign(self, claims: Mapping[str, Any]) -> str:
        """Sign ``claims`` as a compact RS256 JWS carrying this key's ``kid``."""
        return jwt.encode(
            payload=dict(claims),
            key=self.private_key,
            algorithm=SIGNING_ALGORITHM,
            headers={"kid": self.kid},
        )


# Avoids re-decrypting and re-parsing the RSA PEM when the active row is unchanged.
_last_loaded_active: tuple[str, str | None, bytes, SigningKey] | None = None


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


def _build_key_row(
    private_key: RSAPrivateKey,
    public_jwk: dict[str, str],
    pem_bytes: bytes,
    *,
    status: SigningKeyStatus,
    keyring: FederationWrappingKeyring,
    activated_at: datetime | None = None,
) -> tuple[WorkloadIdentitySigningKey, SigningKey]:
    kid = public_jwk["kid"]
    row = WorkloadIdentitySigningKey(
        id=uuid.uuid4(),
        kid=kid,
        public_jwk=public_jwk,
        encrypted_private_key=wrap_private_key(
            pem_bytes, kid=kid, public_jwk=public_jwk, keyring=keyring
        ),
        integrity_mac=compute_row_mac(
            kid=kid, status=status, public_jwk=public_jwk, keyring=keyring
        ),
        status=status,
        activated_at=activated_at,
    )
    signing_key = SigningKey(
        kid=kid,
        private_key=private_key,
        public_jwk=dict(public_jwk),
    )
    return row, signing_key


def _set_row_status(
    row: WorkloadIdentitySigningKey,
    status: SigningKeyStatus,
    *,
    public_jwk: Mapping[str, str],
    keyring: FederationWrappingKeyring,
    activated_at: datetime | None = None,
) -> None:
    row.status = status
    if activated_at is not None:
        row.activated_at = activated_at
    row.integrity_mac = compute_row_mac(
        kid=row.kid, status=status, public_jwk=public_jwk, keyring=keyring
    )


def _decrypt_private_key(
    kid: str,
    public_jwk: Mapping[str, str],
    encrypted_private_key: bytes,
    keyring: FederationWrappingKeyring,
) -> RSAPrivateKey:
    pem_bytes = unwrap_private_key_pem(kid, public_jwk, encrypted_private_key, keyring)
    try:
        loaded = serialization.load_pem_private_key(pem_bytes, password=None)
    except (ValueError, TypeError) as exc:
        raise FederationSigningKeyError(
            f"Failed to load workload identity signing key {kid}."
        ) from exc
    if not isinstance(loaded, RSAPrivateKey):
        raise FederationSigningKeyError(
            f"Expected RSAPrivateKey for signing key {kid}, got {type(loaded).__name__}."
        )
    return loaded


async def _load_signing_key_from_row(
    row: WorkloadIdentitySigningKey, *, keyring: FederationWrappingKeyring
) -> SigningKey:
    global _last_loaded_active
    encrypted_private_key, public_jwk = require_authentic_row(row, keyring=keyring)
    if (
        _last_loaded_active is not None
        and (row.kid, row.integrity_mac, encrypted_private_key)
        == _last_loaded_active[:3]
    ):
        wrap_key_id, _ = parse_envelope(
            encrypted_private_key, prefix=WRAP_ENVELOPE_PREFIX
        )
        keyring.root_secret_for_key_id(wrap_key_id)
        return _last_loaded_active[3]
    private_key = await asyncio.to_thread(
        _decrypt_private_key, row.kid, public_jwk, encrypted_private_key, keyring
    )
    loaded = SigningKey(kid=row.kid, private_key=private_key, public_jwk=public_jwk)
    _last_loaded_active = (row.kid, row.integrity_mac, encrypted_private_key, loaded)
    return loaded


async def _query_active_row(session: AsyncSession) -> WorkloadIdentitySigningKey | None:
    return (
        await session.execute(
            select(WorkloadIdentitySigningKey).where(
                WorkloadIdentitySigningKey.status == SigningKeyStatus.ACTIVE,
            )
        )
    ).scalar_one_or_none()


async def _query_published_jwks(
    session: AsyncSession, *, keyring: FederationWrappingKeyring
) -> tuple[dict[str, str], ...] | None:
    rows = (
        await session.execute(
            select(
                WorkloadIdentitySigningKey.kid,
                WorkloadIdentitySigningKey.status,
                WorkloadIdentitySigningKey.public_jwk,
                WorkloadIdentitySigningKey.integrity_mac,
            )
            .where(WorkloadIdentitySigningKey.status != SigningKeyStatus.RETIRED)
            .order_by(
                WorkloadIdentitySigningKey.created_at.asc(),
                WorkloadIdentitySigningKey.kid.asc(),
            )
        )
    ).all()
    saw_active_row = False
    active_jwk: dict[str, str] | None = None
    others: list[dict[str, str]] = []
    for kid, status, public_jwk, integrity_mac in rows:
        if status == SigningKeyStatus.ACTIVE:
            saw_active_row = True
        if not is_valid_public_jwk(public_jwk) or not is_row_authentic(
            kid=kid,
            status=status,
            public_jwk=public_jwk,
            integrity_mac=integrity_mac,
            keyring=keyring,
        ):
            logger.error(
                "Ignoring workload identity signing key row with invalid integrity MAC",
                kid=kid,
                status=status,
            )
            continue
        jwk = dict(public_jwk)
        if status == SigningKeyStatus.ACTIVE:
            active_jwk = jwk
        else:
            others.append(jwk)
    if active_jwk is None:
        if saw_active_row:
            raise FederationSigningKeyError(
                "Active workload identity signing key failed integrity verification."
            )
        return None
    return (active_jwk, *others)


async def _create_initial_signing_key_locked(
    keyring: FederationWrappingKeyring,
) -> SigningKey:
    """Create a new active signing key in a short locked transaction."""
    async with get_async_session_bypass_rls_context_manager() as writer:
        await pg_advisory_xact_lock(writer, _SIGNING_KEY_LOCK_KEY)
        if (existing := await _query_active_row(writer)) is not None:
            return await _load_signing_key_from_row(existing, keyring=keyring)
        private_key, public_jwk, pem_bytes = await asyncio.to_thread(
            _generate_rsa_keypair
        )
        row, signing_key = _build_key_row(
            private_key,
            public_jwk,
            pem_bytes,
            status=SigningKeyStatus.ACTIVE,
            keyring=keyring,
            activated_at=datetime.now(UTC),
        )
        writer.add(row)
        await writer.commit()
        logger.error(
            "No active workload identity signing key found; generated new active signing key",
            kid=signing_key.kid,
        )
        return signing_key


@alru_cache(ttl=_CACHE_TTL_SECONDS, maxsize=1)
async def get_active_signing_key() -> SigningKey:
    """Return the cached active RS256 signing key, refreshing off-loop on expiry."""
    keyring = resolve_wrapping_keyring()
    async with get_async_session_bypass_rls_context_manager() as reader:
        row = await _query_active_row(reader)
    if row is not None:
        return await _load_signing_key_from_row(row, keyring=keyring)
    return await _create_initial_signing_key_locked(keyring)


@alru_cache(ttl=_CACHE_TTL_SECONDS, maxsize=1)
async def get_published_jwks() -> tuple[dict[str, str], ...]:
    """Return verified published JWKs without private-key decryption."""
    keyring = resolve_wrapping_keyring()
    async with get_async_session_bypass_rls_context_manager() as reader:
        published = await _query_published_jwks(reader, keyring=keyring)
    if published is not None:
        return published
    created = await _create_initial_signing_key_locked(keyring)
    return (created.public_jwk,)


def clear_signing_key_cache() -> None:
    """Drop in-process key caches so the next read queries Postgres."""
    global _last_loaded_active
    _last_loaded_active = None
    get_active_signing_key.cache_clear()
    get_published_jwks.cache_clear()


async def warm_signing_key_on_startup() -> None:
    """Best-effort startup warm so missing or corrupt keys never crash-loop the API."""
    if (
        not config.TRACECAT__WORKLOAD_IDENTITY_KEYRING
        and not config.TRACECAT__EE_MULTI_TENANT
    ):
        logger.warning(
            "TRACECAT__WORKLOAD_IDENTITY_KEYRING is not set; falling back to "
            "TRACECAT__DB_ENCRYPTION_KEY for workload identity signing keys in "
            "single-tenant mode. Set TRACECAT__WORKLOAD_IDENTITY_KEYRING on the "
            "API service to isolate workload identity signing keys from other services."
        )
    try:
        keyring = resolve_wrapping_keyring()
        if (
            config.TRACECAT__WORKLOAD_IDENTITY_KEYRING
            and DB_FALLBACK_KEY_ID in keyring.keys
        ):
            logger.error(
                "TRACECAT__WORKLOAD_IDENTITY_KEYRING still contains 'db-fallback'; "
                "other services holding TRACECAT__DB_ENCRYPTION_KEY can forge "
                "signing key row MACs until you finish rotating and remove it.",
                key_id=DB_FALLBACK_KEY_ID,
            )
        await get_active_signing_key()
        await get_published_jwks()
    except FederationSigningKeyError:
        logger.exception(
            "Failed to load workload identity signing key on startup; "
            "workload identity exchanges will fail until repaired"
        )


async def list_signing_key_statuses(
    session: AsyncSession,
) -> list[tuple[str, str, str]]:
    """Return ``(status, kid, wrap_key_id)`` rows in creation order."""
    rows = (
        (
            await session.execute(
                select(WorkloadIdentitySigningKey).order_by(
                    WorkloadIdentitySigningKey.created_at.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    entries: list[tuple[str, str, str]] = []
    for row in rows:
        if row.encrypted_private_key is not None:
            try:
                wrap_id, _ = parse_envelope(
                    row.encrypted_private_key, prefix=WRAP_ENVELOPE_PREFIX
                )
            except FederationSigningKeyError:
                wrap_id = "invalid"
        else:
            wrap_id = "-"
        entries.append((row.status, row.kid, wrap_id))
    return entries


async def stage_signing_key(session: AsyncSession) -> SigningKey:
    """Insert a new ``staged`` RS256 key so providers cache it before cutover.

    Caller owns the transaction commit.
    """
    keyring = resolve_wrapping_keyring()
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    existing_staged = (
        await session.execute(
            select(WorkloadIdentitySigningKey.kid).where(
                WorkloadIdentitySigningKey.status == SigningKeyStatus.STAGED,
            )
        )
    ).scalar_one_or_none()
    if existing_staged is not None:
        raise ValueError(
            f"A staged signing key already exists ({existing_staged}); promote it first."
        )
    private_key, public_jwk, pem_bytes = await asyncio.to_thread(_generate_rsa_keypair)
    row, signing_key = _build_key_row(
        private_key,
        public_jwk,
        pem_bytes,
        status=SigningKeyStatus.STAGED,
        keyring=keyring,
    )
    session.add(row)
    await session.flush()
    return signing_key


async def promote_staged_signing_key(session: AsyncSession) -> SigningKey:
    """Promote the staged key to ``active`` and move the prior active key to ``retiring``.

    Caller owns the transaction commit.
    """
    keyring = resolve_wrapping_keyring()
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    staged_row = (
        await session.execute(
            select(WorkloadIdentitySigningKey).where(
                WorkloadIdentitySigningKey.status == SigningKeyStatus.STAGED,
            )
        )
    ).scalar_one_or_none()
    if staged_row is None:
        raise ValueError("No staged signing key to promote; stage one first.")
    promoted_key = await _load_signing_key_from_row(staged_row, keyring=keyring)
    if (active_row := await _query_active_row(session)) is not None:
        _, active_jwk = require_authentic_row(active_row, keyring=keyring)
        _set_row_status(
            active_row,
            SigningKeyStatus.RETIRING,
            public_jwk=active_jwk,
            keyring=keyring,
        )
    # Flush before activating so the partial unique active index stays satisfied.
    await session.flush()

    _set_row_status(
        staged_row,
        SigningKeyStatus.ACTIVE,
        public_jwk=promoted_key.public_jwk,
        keyring=keyring,
        activated_at=datetime.now(UTC),
    )
    await session.flush()
    return promoted_key


async def retire_signing_key(
    session: AsyncSession, *, kid: str | None = None
) -> list[str]:
    """Retire ``retiring`` key(s), clearing stored private key, public JWK, and MAC.

    Caller owns the transaction commit.
    """
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    stmt = select(WorkloadIdentitySigningKey).where(
        WorkloadIdentitySigningKey.status == SigningKeyStatus.RETIRING,
    )
    if kid is not None:
        stmt = stmt.where(WorkloadIdentitySigningKey.kid == kid)
    rows = (await session.execute(stmt)).scalars().all()
    if kid is not None and not rows:
        raise ValueError(f"No retiring signing key found with kid {kid!r}.")
    now = datetime.now(UTC)
    retired_kids: list[str] = []
    for row in rows:
        row.status = SigningKeyStatus.RETIRED
        row.retired_at = now
        row.encrypted_private_key = None
        row.public_jwk = None
        row.integrity_mac = None
        retired_kids.append(row.kid)
    await session.flush()
    return retired_kids


async def rewrap_signing_keys(
    session: AsyncSession, *, dry_run: bool = False
) -> tuple[int, int]:
    """Re-wrap non-retired signing keys under ``keyring.current_key_id``.

    Refuses rows wrapped under ``db-fallback`` so a signing key that other
    services could have read under ``TRACECAT__DB_ENCRYPTION_KEY`` is rotated
    with ``stage -> promote -> retire`` instead of reused. Caller owns commit.
    """
    keyring = resolve_wrapping_keyring()
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    rows = (
        (
            await session.execute(
                select(WorkloadIdentitySigningKey)
                .where(WorkloadIdentitySigningKey.status != SigningKeyStatus.RETIRED)
                .order_by(WorkloadIdentitySigningKey.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    rewrapped = 0
    already_current = 0
    for row in rows:
        encrypted_private_key, public_jwk = require_authentic_row(row, keyring=keyring)
        wrap_key_id, _ = parse_envelope(
            encrypted_private_key, prefix=WRAP_ENVELOPE_PREFIX
        )
        mac_key_id, _ = parse_envelope(
            row.integrity_mac or "", prefix=MAC_ENVELOPE_PREFIX
        )
        if wrap_key_id == DB_FALLBACK_KEY_ID:
            raise FederationSigningKeyError(
                f"Signing key {row.kid} was wrapped under {DB_FALLBACK_KEY_ID!r} and may "
                "have been readable by other services; rotate to a new signing key with "
                "stage -> promote -> retire before removing db-fallback from the keyring."
            )
        if (
            wrap_key_id == keyring.current_key_id
            and mac_key_id == keyring.current_key_id
        ):
            already_current += 1
            continue
        pem_bytes = await asyncio.to_thread(
            unwrap_private_key_pem,
            row.kid,
            public_jwk,
            encrypted_private_key,
            keyring,
        )
        if not dry_run:
            row.encrypted_private_key = wrap_private_key(
                pem_bytes, kid=row.kid, public_jwk=public_jwk, keyring=keyring
            )
            _set_row_status(
                row,
                SigningKeyStatus(row.status),
                public_jwk=public_jwk,
                keyring=keyring,
            )
        rewrapped += 1
    if not dry_run and rewrapped:
        await session.flush()
    return rewrapped, already_current
