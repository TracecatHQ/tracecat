"""API-only versioned wrapping keyring and row authentication for workload identity."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
from collections.abc import Mapping
from typing import Final, Self, TypeGuard

import orjson
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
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

from tracecat import config
from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.auth.secrets import MissingRequiredSecretError, get_db_encryption_key
from tracecat.db.models import WorkloadIdentitySigningKey
from tracecat.logger import logger

WRAP_ENVELOPE_PREFIX: Final[str] = "fed1:"
MAC_ENVELOPE_PREFIX: Final[str] = "fedmac1:"
DB_FALLBACK_KEY_ID: Final[str] = "db-fallback"
# ``fedmac1:<id>:<64-hex-chars>`` must fit inside ``integrity_mac`` String(128):
# 128 - len("fedmac1:") - len(":") - 64 = 55.
MAX_WRAPPING_KEY_ID_LENGTH: Final[int] = 55

# Immutable once keys exist: changing these labels makes stored keys unreadable.
_WRAP_KEY_INFO: Final[bytes] = b"tracecat-workload-identity:wrap:v1"
_MAC_KEY_INFO: Final[bytes] = b"tracecat-workload-identity:mac:v1"
_NONCE_BYTES: Final[int] = 12
_TAG_BYTES: Final[int] = 16


def _validate_wrapping_key_id(value: str) -> str:
    if (
        not value
        or not value.isascii()
        or ":" in value
        or any(ch.isspace() for ch in value)
        or len(value) > MAX_WRAPPING_KEY_ID_LENGTH
    ):
        raise ValueError(
            "wrapping key id must be 1-55 printable ASCII characters without ':' or whitespace"
        )
    return value


class FederationWrappingKeyring(BaseModel):
    """Versioned API-only keyring that wraps and authenticates signing key rows."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    current_key_id: str
    keys: dict[str, SecretStr]

    @field_validator("current_key_id")
    @classmethod
    def validate_current_key_id(cls, value: str) -> str:
        return _validate_wrapping_key_id(value)

    @field_validator("keys")
    @classmethod
    def validate_keys(cls, value: dict[str, SecretStr]) -> dict[str, SecretStr]:
        if not value:
            raise ValueError("keys cannot be empty")
        for key_id, root_secret in value.items():
            _validate_wrapping_key_id(key_id)
            if not root_secret.get_secret_value():
                raise ValueError("root secrets cannot be empty")
        return value

    @model_validator(mode="after")
    def validate_current_key_is_present(self) -> Self:
        if self.current_key_id not in self.keys:
            raise ValueError("current_key_id must be present in keys")
        return self

    def root_secret_for_key_id(self, key_id: str) -> bytes:
        """Return the root secret bytes for ``key_id``, or raise if unknown."""
        if (secret := self.keys.get(key_id)) is None:
            raise FederationSigningKeyError(
                f"Wrapping key id {key_id!r} is not in TRACECAT__WORKLOAD_IDENTITY_KEYRING."
            )
        return secret.get_secret_value().encode("utf-8")


def resolve_wrapping_keyring() -> FederationWrappingKeyring:
    """Return the active wrapping keyring or fall back on single-tenant installs."""
    if config.TRACECAT__WORKLOAD_IDENTITY_KEYRING:
        parsed: FederationWrappingKeyring | None = None
        try:
            parsed = FederationWrappingKeyring.model_validate_json(
                config.TRACECAT__WORKLOAD_IDENTITY_KEYRING
            )
        except ValidationError:
            pass
        # Raise after the handler exits so ValidationError is not chained as __context__.
        if parsed is None:
            raise FederationSigningKeyError(
                "TRACECAT__WORKLOAD_IDENTITY_KEYRING is invalid."
            )
        return parsed
    if config.TRACECAT__EE_MULTI_TENANT:
        raise FederationSigningKeyError(
            "TRACECAT__WORKLOAD_IDENTITY_KEYRING must be set in multi-tenant mode."
        )
    try:
        db_key = get_db_encryption_key()
    except MissingRequiredSecretError as exc:
        raise FederationSigningKeyError(
            "Neither TRACECAT__WORKLOAD_IDENTITY_KEYRING nor TRACECAT__DB_ENCRYPTION_KEY is set."
        ) from exc
    return FederationWrappingKeyring(
        current_key_id=DB_FALLBACK_KEY_ID,
        keys={DB_FALLBACK_KEY_ID: SecretStr(db_key)},
    )


def parse_envelope(raw: str | bytes, *, prefix: str) -> tuple[str, str]:
    """Split ``<prefix><key_id>:<payload>`` into ``(key_id, payload)``.

    Raises:
        FederationSigningKeyError: ``raw`` is not ASCII or does not match ``prefix``.
    """
    if isinstance(raw, bytes):
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError as exc:
            raise FederationSigningKeyError(
                "Workload identity key envelope is not valid ASCII."
            ) from exc
    else:
        text = raw
    if not text.startswith(prefix):
        raise FederationSigningKeyError(
            "Workload identity key envelope has an unrecognized prefix."
        )
    key_id, sep, payload = text[len(prefix) :].partition(":")
    if not sep or not key_id or not payload:
        raise FederationSigningKeyError("Workload identity key envelope is malformed.")
    return key_id, payload


def _derive_subkey(root_secret: bytes, *, info: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=info,
    ).derive(root_secret)


def _private_key_aad(header: bytes, kid: str, public_jwk: Mapping[str, str]) -> bytes:
    return header + orjson.dumps(
        {"kid": kid, "public_jwk": dict(public_jwk)},
        option=orjson.OPT_SORT_KEYS,
    )


def _row_mac_payload(kid: str, status: str, public_jwk: Mapping[str, str]) -> bytes:
    return orjson.dumps(
        {"kid": kid, "public_jwk": dict(public_jwk), "status": status},
        option=orjson.OPT_SORT_KEYS,
    )


def wrap_private_key(
    pem_bytes: bytes,
    *,
    kid: str,
    public_jwk: Mapping[str, str],
    keyring: FederationWrappingKeyring,
) -> bytes:
    """Wrap PKCS#8 private key PEM with AES-256-GCM bound to ``(kid, public_jwk)``."""
    key_id = keyring.current_key_id
    wrap_key = _derive_subkey(
        keyring.root_secret_for_key_id(key_id), info=_WRAP_KEY_INFO
    )
    nonce = os.urandom(_NONCE_BYTES)
    header = f"{WRAP_ENVELOPE_PREFIX}{key_id}:".encode("ascii")
    sealed = AESGCM(wrap_key).encrypt(
        nonce, pem_bytes, _private_key_aad(header, kid, public_jwk)
    )
    return header + base64.urlsafe_b64encode(nonce + sealed)


def unwrap_private_key_pem(
    kid: str,
    public_jwk: Mapping[str, str],
    encrypted_private_key: bytes,
    keyring: FederationWrappingKeyring,
) -> bytes:
    """Decrypt and authenticate a wrapped private key PEM under ``keyring``."""
    key_id, payload_b64 = parse_envelope(
        encrypted_private_key, prefix=WRAP_ENVELOPE_PREFIX
    )
    try:
        raw = base64.urlsafe_b64decode(payload_b64)
    except (binascii.Error, ValueError) as exc:
        raise FederationSigningKeyError(
            f"Workload identity signing key {kid} ciphertext encoding is invalid."
        ) from exc
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise FederationSigningKeyError(
            f"Workload identity signing key {kid} ciphertext is truncated."
        )
    wrap_key = _derive_subkey(
        keyring.root_secret_for_key_id(key_id), info=_WRAP_KEY_INFO
    )
    header = f"{WRAP_ENVELOPE_PREFIX}{key_id}:".encode("ascii")
    try:
        return AESGCM(wrap_key).decrypt(
            raw[:_NONCE_BYTES],
            raw[_NONCE_BYTES:],
            _private_key_aad(header, kid, public_jwk),
        )
    except InvalidTag as exc:
        raise FederationSigningKeyError(
            f"Failed to decrypt workload identity signing key {kid}."
        ) from exc


def _row_mac_hex(
    root_secret: bytes, kid: str, status: str, public_jwk: Mapping[str, str]
) -> str:
    mac_key = _derive_subkey(root_secret, info=_MAC_KEY_INFO)
    return hmac.new(
        mac_key, _row_mac_payload(kid, status, public_jwk), hashlib.sha256
    ).hexdigest()


def compute_row_mac(
    *,
    kid: str,
    status: str,
    public_jwk: Mapping[str, str],
    keyring: FederationWrappingKeyring,
) -> str:
    """Return the HMAC-SHA256 tag binding ``(kid, status, public_jwk)``."""
    key_id = keyring.current_key_id
    digest = _row_mac_hex(
        keyring.root_secret_for_key_id(key_id), kid, status, public_jwk
    )
    return f"{MAC_ENVELOPE_PREFIX}{key_id}:{digest}"


def is_valid_public_jwk(value: object) -> TypeGuard[Mapping[str, str]]:
    """Return whether ``value`` is a non-empty string-to-string JWK mapping."""
    return (
        isinstance(value, Mapping)
        and bool(value)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
    )


def is_row_authentic(
    *,
    kid: str,
    status: str,
    public_jwk: object,
    integrity_mac: object,
    keyring: FederationWrappingKeyring,
) -> bool:
    """Return whether ``integrity_mac`` authenticates ``(kid, status, public_jwk)``.

    Binds the key id, lifecycle status, and full public JWK under the
    HMAC-SHA256 subkey for the envelope's wrapping key id, without reading or
    decrypting the private key ciphertext.
    """
    if (
        not is_valid_public_jwk(public_jwk)
        or not isinstance(integrity_mac, str)
        or not integrity_mac.isascii()
    ):
        return False
    try:
        key_id, expected_hex = parse_envelope(integrity_mac, prefix=MAC_ENVELOPE_PREFIX)
        root_secret = keyring.root_secret_for_key_id(key_id)
    except FederationSigningKeyError:
        return False
    actual_hex = _row_mac_hex(root_secret, kid, status, public_jwk)
    return hmac.compare_digest(actual_hex, expected_hex)


def require_authentic_row(
    row: WorkloadIdentitySigningKey, *, keyring: FederationWrappingKeyring
) -> tuple[bytes, dict[str, str]]:
    """Verify ``row`` has key material and a valid MAC, or log and raise."""
    if (
        row.encrypted_private_key is None
        or not is_valid_public_jwk(row.public_jwk)
        or not is_row_authentic(
            kid=row.kid,
            status=row.status,
            public_jwk=row.public_jwk,
            integrity_mac=row.integrity_mac,
            keyring=keyring,
        )
    ):
        logger.error(
            "Workload identity signing key row failed integrity verification",
            kid=row.kid,
            status=row.status,
        )
        raise FederationSigningKeyError(
            f"Workload identity signing key {row.kid} failed integrity verification."
        )
    return row.encrypted_private_key, dict(row.public_jwk)
