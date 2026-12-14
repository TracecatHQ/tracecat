"""DB-backed wrapped and authenticated RS256 signing keys for LLM federation.

Keys live in ``llm_federation_signing_key``. Private keys are encrypted with
AES-256-GCM and published row identities ``(kid, status, public_jwk)`` are
authenticated with HMAC-SHA256 under ``TRACECAT__LLM_FEDERATION_KEYRING`` (an
API-only versioned JSON keyring matching ``TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING``).
In single-tenant self-hosted installs without ``TRACECAT__LLM_FEDERATION_KEYRING``,
keys fall back to ``TRACECAT__DB_ENCRYPTION_KEY`` with a startup warning; in
multi-tenant mode the dedicated keyring is mandatory.

Operator rotation with overlap::

    python -m tracecat.agent.federation.keys status
    python -m tracecat.agent.federation.keys stage
    # Wait for pods' caches (60s) and provider JWKS caches (and have orgs that
    # used Copy JWKS paste the updated key set) before promoting.
    python -m tracecat.agent.federation.keys promote
    # Wait past assertion lifetime (5m) and provider JWKS caches.
    python -m tracecat.agent.federation.keys retire
    # After rotating TRACECAT__LLM_FEDERATION_KEYRING:
    python -m tracecat.agent.federation.keys rewrap [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import hmac
import os
import time
import uuid
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final, Self
from weakref import WeakKeyDictionary

import jwt
import orjson
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import (
    BaseModel,
    ConfigDict,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.auth.secrets import MissingRequiredSecretError, get_db_encryption_key
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock
from tracecat.db.models import LLMFederationSigningKey
from tracecat.logger import logger

SIGNING_ALGORITHM: Final[str] = "RS256"
_RSA_KEY_BITS: Final[int] = 2048
_RSA_PUBLIC_EXPONENT: Final[int] = 65537
_CACHE_TTL_SECONDS: Final[float] = 60.0
_SIGNING_KEY_LOCK_KEY: Final[int] = derive_lock_key_from_parts(
    "tracecat.llm_federation.signing_key"
)
_WRAP_PREFIX: Final[bytes] = b"fed1:"
_MAC_PREFIX: Final[str] = "fedmac1:"
_WRAP_KEY_INFO: Final[bytes] = b"tracecat-llm-federation:wrap:v1"
_MAC_KEY_INFO: Final[bytes] = b"tracecat-llm-federation:mac:v1"
_NONCE_BYTES: Final[int] = 12
_TAG_BYTES: Final[int] = 16
_DB_FALLBACK_KEY_ID: Final[str] = "db-fallback"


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


class FederationWrappingKeyring(BaseModel):
    """Versioned API-only keyring that wraps and authenticates signing key rows."""

    model_config = ConfigDict(frozen=True)

    current_key_id: str
    keys: dict[str, SecretStr]

    @field_validator("current_key_id")
    @classmethod
    def validate_current_key_id(cls, value: str) -> str:
        if not value or ":" in value:
            raise ValueError("current_key_id must be non-empty and cannot contain ':'")
        return value

    @field_validator("keys")
    @classmethod
    def validate_keys(cls, value: dict[str, SecretStr]) -> dict[str, SecretStr]:
        if not value:
            raise ValueError("keys cannot be empty")
        for key_id, root_secret in value.items():
            if not key_id or ":" in key_id:
                raise ValueError("key ids must be non-empty and cannot contain ':'")
            if not root_secret.get_secret_value():
                raise ValueError("root secrets cannot be empty")
        return value

    @model_validator(mode="after")
    def validate_current_key_is_present(self) -> Self:
        if self.current_key_id not in self.keys:
            raise ValueError("current_key_id must be present in keys")
        return self

    def root_secret_bytes(self, key_id: str) -> bytes | None:
        if (secret := self.keys.get(key_id)) is None:
            return None
        return secret.get_secret_value().encode("utf-8")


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


def _resolve_wrapping_keyring() -> tuple[FederationWrappingKeyring, bool]:
    """Return ``(keyring, used_single_tenant_fallback)`` for wrapping & MAC checks."""
    raw = config.TRACECAT__LLM_FEDERATION_KEYRING
    if raw:
        try:
            return FederationWrappingKeyring.model_validate_json(raw), False
        except ValidationError as exc:
            raise FederationSigningKeyError(
                "TRACECAT__LLM_FEDERATION_KEYRING is invalid."
            ) from exc
    if config.TRACECAT__EE_MULTI_TENANT:
        raise FederationSigningKeyError(
            "TRACECAT__LLM_FEDERATION_KEYRING must be set in multi-tenant mode."
        )
    try:
        db_key = get_db_encryption_key()
    except MissingRequiredSecretError as exc:
        raise FederationSigningKeyError(
            "Neither TRACECAT__LLM_FEDERATION_KEYRING nor TRACECAT__DB_ENCRYPTION_KEY is set."
        ) from exc
    return (
        FederationWrappingKeyring(
            current_key_id=_DB_FALLBACK_KEY_ID,
            keys={_DB_FALLBACK_KEY_ID: SecretStr(db_key)},
        ),
        True,
    )


def _derive_subkey(root_secret: bytes, *, info: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=info,
    ).derive(root_secret)


def _private_key_aad(kid: str, public_jwk: Mapping[str, str]) -> bytes:
    return orjson.dumps(
        {"kid": kid, "public_jwk": dict(public_jwk)},
        option=orjson.OPT_SORT_KEYS,
    )


def _row_mac_payload(kid: str, status: str, public_jwk: Mapping[str, str]) -> bytes:
    return orjson.dumps(
        {"kid": kid, "public_jwk": dict(public_jwk), "status": status},
        option=orjson.OPT_SORT_KEYS,
    )


def _wrap_private_key(
    pem_bytes: bytes,
    *,
    kid: str,
    public_jwk: Mapping[str, str],
    keyring: FederationWrappingKeyring,
) -> bytes:
    key_id = keyring.current_key_id
    root_secret = keyring.root_secret_bytes(key_id)
    if root_secret is None:
        raise FederationSigningKeyError(
            f"Current wrapping key id {key_id!r} missing from keyring."
        )
    wrap_key = _derive_subkey(root_secret, info=_WRAP_KEY_INFO)
    nonce = os.urandom(_NONCE_BYTES)
    header = _WRAP_PREFIX + key_id.encode("ascii") + b":"
    aad = header + _private_key_aad(kid, public_jwk)
    sealed = AESGCM(wrap_key).encrypt(nonce, pem_bytes, aad)
    return header + base64.urlsafe_b64encode(nonce + sealed)


def _parse_wrap_key_id(encrypted_private_key: bytes) -> str | None:
    if not encrypted_private_key.startswith(_WRAP_PREFIX):
        return None
    rest = encrypted_private_key[len(_WRAP_PREFIX) :]
    key_id_bytes, sep, _ = rest.partition(b":")
    if not sep or not key_id_bytes:
        return None
    try:
        return key_id_bytes.decode("ascii")
    except UnicodeDecodeError:
        return None


def _unwrap_private_key_pem(
    kid: str,
    public_jwk: Mapping[str, str],
    encrypted_private_key: bytes,
    keyring: FederationWrappingKeyring,
) -> bytes:
    if not encrypted_private_key.startswith(_WRAP_PREFIX):
        raise FederationSigningKeyError(
            f"LLM federation signing key {kid} has an unrecognized ciphertext format."
        )
    rest = encrypted_private_key[len(_WRAP_PREFIX) :]
    key_id_bytes, sep, payload_b64 = rest.partition(b":")
    if not sep or not key_id_bytes or not payload_b64:
        raise FederationSigningKeyError(
            f"LLM federation signing key {kid} has a malformed ciphertext envelope."
        )
    try:
        key_id = key_id_bytes.decode("ascii")
        raw = base64.urlsafe_b64decode(payload_b64)
    except (UnicodeDecodeError, binascii.Error, ValueError) as exc:
        raise FederationSigningKeyError(
            f"LLM federation signing key {kid} ciphertext encoding is invalid."
        ) from exc
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise FederationSigningKeyError(
            f"LLM federation signing key {kid} ciphertext is truncated."
        )
    root_secret = keyring.root_secret_bytes(key_id)
    if root_secret is None:
        raise FederationSigningKeyError(
            f"Wrapping key id {key_id!r} for signing key {kid} is not in the keyring."
        )
    wrap_key = _derive_subkey(root_secret, info=_WRAP_KEY_INFO)
    header = _WRAP_PREFIX + key_id_bytes + b":"
    aad = header + _private_key_aad(kid, public_jwk)
    try:
        return AESGCM(wrap_key).decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], aad)
    except InvalidTag as exc:
        raise FederationSigningKeyError(
            f"Failed to decrypt LLM federation signing key {kid}."
        ) from exc


def _compute_row_mac(
    *,
    kid: str,
    status: str,
    public_jwk: Mapping[str, str],
    keyring: FederationWrappingKeyring,
) -> str:
    key_id = keyring.current_key_id
    root_secret = keyring.root_secret_bytes(key_id)
    if root_secret is None:
        raise FederationSigningKeyError(
            f"Current wrapping key id {key_id!r} missing from keyring."
        )
    mac_key = _derive_subkey(root_secret, info=_MAC_KEY_INFO)
    digest = hmac.new(
        mac_key, _row_mac_payload(kid, status, public_jwk), hashlib.sha256
    ).hexdigest()
    return f"{_MAC_PREFIX}{key_id}:{digest}"


def _parse_mac_key_id(integrity_mac: str | None) -> str | None:
    if not integrity_mac or not integrity_mac.startswith(_MAC_PREFIX):
        return None
    rest = integrity_mac[len(_MAC_PREFIX) :]
    key_id, sep, digest = rest.partition(":")
    if not sep or not key_id or not digest:
        return None
    return key_id


def _verify_row_mac(
    *,
    kid: str,
    status: str,
    public_jwk: Mapping[str, str] | None,
    integrity_mac: str | None,
    keyring: FederationWrappingKeyring,
) -> bool:
    if (
        public_jwk is None
        or not integrity_mac
        or not integrity_mac.startswith(_MAC_PREFIX)
    ):
        return False
    rest = integrity_mac[len(_MAC_PREFIX) :]
    key_id, sep, expected_hex = rest.partition(":")
    if not sep or not key_id or not expected_hex:
        return False
    root_secret = keyring.root_secret_bytes(key_id)
    if root_secret is None:
        return False
    mac_key = _derive_subkey(root_secret, info=_MAC_KEY_INFO)
    actual_hex = hmac.new(
        mac_key, _row_mac_payload(kid, status, public_jwk), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(actual_hex, expected_hex)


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


def _decrypt_private_key(
    kid: str,
    public_jwk: Mapping[str, str],
    encrypted_private_key: bytes,
    keyring: FederationWrappingKeyring,
) -> RSAPrivateKey:
    pem_bytes = _unwrap_private_key_pem(kid, public_jwk, encrypted_private_key, keyring)
    try:
        loaded = serialization.load_pem_private_key(pem_bytes, password=None)
    except (ValueError, TypeError) as exc:
        raise FederationSigningKeyError(
            f"Failed to load LLM federation signing key {kid}."
        ) from exc
    if not isinstance(loaded, RSAPrivateKey):
        raise FederationSigningKeyError(
            f"Expected RSAPrivateKey for signing key {kid}, got {type(loaded).__name__}."
        )
    return loaded


async def _load_signing_key_from_row(
    row: LLMFederationSigningKey,
    *,
    keyring: FederationWrappingKeyring,
) -> SigningKey:
    if (
        row.encrypted_private_key is None
        or row.public_jwk is None
        or not _verify_row_mac(
            kid=row.kid,
            status=row.status,
            public_jwk=row.public_jwk,
            integrity_mac=row.integrity_mac,
            keyring=keyring,
        )
    ):
        logger.error(
            "LLM federation signing key row failed integrity verification",
            kid=row.kid,
            status=row.status,
        )
        raise FederationSigningKeyError(
            f"LLM federation signing key {row.kid} failed integrity verification."
        )
    private_key = await asyncio.to_thread(
        _decrypt_private_key,
        row.kid,
        row.public_jwk,
        row.encrypted_private_key,
        keyring,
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
    *,
    keyring: FederationWrappingKeyring,
) -> tuple[dict[str, str], ...] | None:
    rows = (
        await session.execute(
            select(
                LLMFederationSigningKey.kid,
                LLMFederationSigningKey.status,
                LLMFederationSigningKey.public_jwk,
                LLMFederationSigningKey.integrity_mac,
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
    saw_active_row = False
    active_jwk: dict[str, str] | None = None
    others: list[dict[str, str]] = []
    for kid, status, public_jwk, integrity_mac in rows:
        if status == SigningKeyStatus.ACTIVE.value:
            saw_active_row = True
        if public_jwk is None or not _verify_row_mac(
            kid=kid,
            status=status,
            public_jwk=public_jwk,
            integrity_mac=integrity_mac,
            keyring=keyring,
        ):
            logger.error(
                "Ignoring LLM federation signing key row with invalid integrity MAC",
                kid=kid,
                status=status,
            )
            continue
        if status == SigningKeyStatus.ACTIVE.value:
            active_jwk = dict(public_jwk)
        else:
            others.append(dict(public_jwk))
    if active_jwk is None:
        if saw_active_row:
            raise FederationSigningKeyError(
                "Active LLM federation signing key failed integrity verification."
            )
        return None
    return (active_jwk, *others)


async def _create_initial_signing_key_locked(
    keyring: FederationWrappingKeyring,
) -> SigningKey:
    """Create the initial active signing key in a short locked transaction."""
    async with get_async_session_bypass_rls_context_manager() as writer:
        await pg_advisory_xact_lock(writer, _SIGNING_KEY_LOCK_KEY)
        if (existing := await _query_active_row(writer)) is not None:
            return await _load_signing_key_from_row(existing, keyring=keyring)
        private_key, public_jwk, pem_bytes = await asyncio.to_thread(
            _generate_rsa_keypair
        )
        kid = public_jwk["kid"]
        status_value = SigningKeyStatus.ACTIVE.value
        row = LLMFederationSigningKey(
            id=uuid.uuid4(),
            kid=kid,
            public_jwk=public_jwk,
            encrypted_private_key=_wrap_private_key(
                pem_bytes, kid=kid, public_jwk=public_jwk, keyring=keyring
            ),
            integrity_mac=_compute_row_mac(
                kid=kid,
                status=status_value,
                public_jwk=public_jwk,
                keyring=keyring,
            ),
            status=status_value,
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
    keyring, _ = _resolve_wrapping_keyring()
    async with get_async_session_bypass_rls_context_manager() as reader:
        row = await _query_active_row(reader)
    key = (
        await _load_signing_key_from_row(row, keyring=keyring)
        if row is not None
        else await _create_initial_signing_key_locked(keyring)
    )
    _cached_active_key = _ActiveKeyCacheEntry(
        key=key,
        expires_at=time.monotonic() + _CACHE_TTL_SECONDS,
    )
    return key


async def _refresh_published_jwks() -> tuple[dict[str, str], ...]:
    global _cached_jwks
    keyring, _ = _resolve_wrapping_keyring()
    async with get_async_session_bypass_rls_context_manager() as reader:
        published = await _query_published_jwks(reader, keyring=keyring)
    if published is None:
        await _create_initial_signing_key_locked(keyring)
        async with get_async_session_bypass_rls_context_manager() as reader:
            published = await _query_published_jwks(reader, keyring=keyring)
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
    """Return verified published JWKs without private-key decryption."""
    if _cached_jwks is not None and time.monotonic() < _cached_jwks.expires_at:
        return _cached_jwks.keys
    return await _coalesce_per_loop(_inflight_jwks, _refresh_published_jwks)


async def warm_signing_key_on_startup() -> bool:
    """Best-effort startup warm so missing or corrupt keys never crash-loop the API."""
    try:
        _, used_fallback = _resolve_wrapping_keyring()
        if used_fallback:
            logger.warning(
                "TRACECAT__LLM_FEDERATION_KEYRING is not set; falling back to "
                "TRACECAT__DB_ENCRYPTION_KEY for LLM federation signing keys in "
                "single-tenant mode. Set TRACECAT__LLM_FEDERATION_KEYRING on the "
                "API service to isolate federation signing keys from other services."
            )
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
    keyring, _ = _resolve_wrapping_keyring()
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
    kid = public_jwk["kid"]
    status_value = SigningKeyStatus.STAGED.value
    row = LLMFederationSigningKey(
        id=uuid.uuid4(),
        kid=kid,
        public_jwk=public_jwk,
        encrypted_private_key=_wrap_private_key(
            pem_bytes, kid=kid, public_jwk=public_jwk, keyring=keyring
        ),
        integrity_mac=_compute_row_mac(
            kid=kid, status=status_value, public_jwk=public_jwk, keyring=keyring
        ),
        status=status_value,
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
    keyring, _ = _resolve_wrapping_keyring()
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
    # Verify integrity and decryptability before activating so a tampered row cannot promote.
    promoted_key = await _load_signing_key_from_row(staged_row, keyring=keyring)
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
        if active_row.public_jwk is None or not _verify_row_mac(
            kid=active_row.kid,
            status=active_row.status,
            public_jwk=active_row.public_jwk,
            integrity_mac=active_row.integrity_mac,
            keyring=keyring,
        ):
            raise FederationSigningKeyError(
                f"Active signing key {active_row.kid} failed integrity verification."
            )
        active_row.status = SigningKeyStatus.RETIRING.value
        active_row.integrity_mac = _compute_row_mac(
            kid=active_row.kid,
            status=active_row.status,
            public_jwk=active_row.public_jwk,
            keyring=keyring,
        )
    # Flush before activating so the partial unique active index stays satisfied.
    await session.flush()

    staged_row.status = SigningKeyStatus.ACTIVE.value
    staged_row.activated_at = datetime.now(UTC)
    staged_row.integrity_mac = _compute_row_mac(
        kid=staged_row.kid,
        status=staged_row.status,
        public_jwk=promoted_key.public_jwk,
        keyring=keyring,
    )
    await session.flush()
    return SigningKey(
        kid=promoted_key.kid,
        private_key=promoted_key.private_key,
        public_jwk=promoted_key.public_jwk,
        status=SigningKeyStatus.ACTIVE,
    )


async def retire_signing_key(
    session: AsyncSession, *, kid: str | None = None
) -> list[str]:
    """Retire ``retiring`` key(s), clearing stored private key, public JWK, and MAC.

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
        row.integrity_mac = None
        retired_kids.append(row.kid)
    await session.flush()
    return retired_kids


async def rewrap_signing_keys(
    session: AsyncSession, *, dry_run: bool = False
) -> tuple[int, int]:
    """Re-wrap non-retired signing keys under ``keyring.current_key_id``.

    Returns ``(rewrapped_count, already_current_count)``. Caller owns commit.
    """
    keyring, _ = _resolve_wrapping_keyring()
    await pg_advisory_xact_lock(session, _SIGNING_KEY_LOCK_KEY)
    rows = (
        (
            await session.execute(
                select(LLMFederationSigningKey)
                .where(LLMFederationSigningKey.status.in_(_PUBLISHED_STATUS_VALUES))
                .order_by(LLMFederationSigningKey.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    rewrapped = 0
    already_current = 0
    for row in rows:
        if (
            row.encrypted_private_key is None
            or row.public_jwk is None
            or not _verify_row_mac(
                kid=row.kid,
                status=row.status,
                public_jwk=row.public_jwk,
                integrity_mac=row.integrity_mac,
                keyring=keyring,
            )
        ):
            raise FederationSigningKeyError(
                f"Cannot rewrap signing key {row.kid}: integrity verification failed."
            )
        wrap_key_id = _parse_wrap_key_id(row.encrypted_private_key)
        mac_key_id = _parse_mac_key_id(row.integrity_mac)
        if (
            wrap_key_id == keyring.current_key_id
            and mac_key_id == keyring.current_key_id
        ):
            already_current += 1
            continue
        pem_bytes = await asyncio.to_thread(
            _unwrap_private_key_pem,
            row.kid,
            row.public_jwk,
            row.encrypted_private_key,
            keyring,
        )
        if not dry_run:
            row.encrypted_private_key = _wrap_private_key(
                pem_bytes,
                kid=row.kid,
                public_jwk=row.public_jwk,
                keyring=keyring,
            )
            row.integrity_mac = _compute_row_mac(
                kid=row.kid,
                status=row.status,
                public_jwk=row.public_jwk,
                keyring=keyring,
            )
        rewrapped += 1
    if not dry_run and rewrapped:
        await session.flush()
    return rewrapped, already_current


async def _run_cli(
    command: str, *, kid: str | None = None, dry_run: bool = False
) -> None:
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
            wrap_id = (
                _parse_wrap_key_id(row.encrypted_private_key)
                if row.encrypted_private_key is not None
                else "-"
            )
            print(f"{row.status:9s} {row.kid} (wrap={wrap_id})")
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
        elif command == "rewrap":
            rewrapped, current = await rewrap_signing_keys(session, dry_run=dry_run)
            if dry_run:
                print(f"would rewrap {rewrapped}, already current {current}")
            else:
                await session.commit()
                print(f"rewrapped {rewrapped}, already current {current}")
    clear_signing_key_cache()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Manage LLM workload identity RS256 signing keys (stage -> promote -> retire, "
            "or rewrap after rotating TRACECAT__LLM_FEDERATION_KEYRING). Orgs that pasted "
            "a key set with Copy JWKS must paste the updated JWKS after stage and before promote."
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
    rewrap_parser = sub.add_parser(
        "rewrap",
        help="Re-wrap and re-authenticate active/staged/retiring keys under current_key_id.",
    )
    rewrap_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report counts without writing changes.",
    )
    args = parser.parse_args()
    kid: str | None = args.kid if args.command == "retire" else None
    dry_run: bool = bool(args.dry_run) if args.command == "rewrap" else False
    asyncio.run(_run_cli(args.command, kid=kid, dry_run=dry_run))


if __name__ == "__main__":
    main()
