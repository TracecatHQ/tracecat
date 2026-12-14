"""API-only versioned wrapping keyring and row authentication for LLM federation.

Mirrors ``TemporalPayloadKeyring``: a JSON keyring mapping key IDs to root
secrets plus ``current_key_id``. Each keyring entry derives two domain-separated
32-byte HKDF-SHA256 subkeys:

- AES-256-GCM wrapping key for ``llm_federation_signing_key.encrypted_private_key``
  (with AAD binding the envelope header, ``kid``, and ``public_jwk``).
- HMAC-SHA256 key for ``llm_federation_signing_key.integrity_mac``, binding
  ``(kid, status, public_jwk)`` so published JWKS can be verified without
  touching private key bytes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
from collections.abc import Mapping
from typing import Final, Self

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
from tracecat.db.models import LLMFederationSigningKey
from tracecat.logger import logger

WRAP_ENVELOPE_PREFIX: Final[str] = "fed1:"
MAC_ENVELOPE_PREFIX: Final[str] = "fedmac1:"
DB_FALLBACK_KEY_ID: Final[str] = "db-fallback"
# ``fedmac1:<id>:<64-hex-chars>`` must fit inside ``integrity_mac`` String(128):
# 128 - len("fedmac1:") - len(":") - 64 = 55.
MAX_WRAPPING_KEY_ID_LENGTH: Final[int] = 55

_WRAP_KEY_INFO: Final[bytes] = b"tracecat-llm-federation:wrap:v1"
_MAC_KEY_INFO: Final[bytes] = b"tracecat-llm-federation:mac:v1"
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
                f"Wrapping key id {key_id!r} is not in TRACECAT__LLM_FEDERATION_KEYRING."
            )
        return secret.get_secret_value().encode("utf-8")


def _parse_keyring_json(raw: str) -> FederationWrappingKeyring | None:
    """Parse JSON keyring and swallow raw ValidationError before returning."""
    try:
        return FederationWrappingKeyring.model_validate_json(raw)
    except ValidationError:
        return None


def resolve_wrapping_keyring() -> FederationWrappingKeyring:
    """Return the active wrapping keyring or fall back on single-tenant installs."""
    if config.TRACECAT__LLM_FEDERATION_KEYRING:
        parsed = _parse_keyring_json(config.TRACECAT__LLM_FEDERATION_KEYRING)
        if parsed is None:
            raise FederationSigningKeyError(
                "TRACECAT__LLM_FEDERATION_KEYRING is invalid."
            )
        return parsed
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
                "LLM federation key envelope is not valid ASCII."
            ) from exc
    else:
        text = raw
    if not text.startswith(prefix):
        raise FederationSigningKeyError(
            "LLM federation key envelope has an unrecognized prefix."
        )
    key_id, sep, payload = text[len(prefix) :].partition(":")
    if not sep or not key_id or not payload:
        raise FederationSigningKeyError("LLM federation key envelope is malformed.")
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
            f"LLM federation signing key {kid} ciphertext encoding is invalid."
        ) from exc
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise FederationSigningKeyError(
            f"LLM federation signing key {kid} ciphertext is truncated."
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
            f"Failed to decrypt LLM federation signing key {kid}."
        ) from exc


def compute_row_mac(
    *,
    kid: str,
    status: str,
    public_jwk: Mapping[str, str],
    keyring: FederationWrappingKeyring,
) -> str:
    """Return the HMAC-SHA256 tag binding ``(kid, status, public_jwk)``."""
    key_id = keyring.current_key_id
    mac_key = _derive_subkey(keyring.root_secret_for_key_id(key_id), info=_MAC_KEY_INFO)
    digest = hmac.new(
        mac_key, _row_mac_payload(kid, status, public_jwk), hashlib.sha256
    ).hexdigest()
    return f"{MAC_ENVELOPE_PREFIX}{key_id}:{digest}"


def is_row_authentic(
    *,
    kid: str,
    status: str,
    public_jwk: Mapping[str, str] | None,
    integrity_mac: str | None,
    keyring: FederationWrappingKeyring,
) -> bool:
    """Return whether ``integrity_mac`` authenticates ``(kid, status, public_jwk)``.

    Binds the key id, lifecycle status, and full public JWK under the
    HMAC-SHA256 subkey for the envelope's wrapping key id, without reading or
    decrypting the private key ciphertext.
    """
    if public_jwk is None or integrity_mac is None:
        return False
    try:
        key_id, expected_hex = parse_envelope(integrity_mac, prefix=MAC_ENVELOPE_PREFIX)
        root_secret = keyring.root_secret_for_key_id(key_id)
    except FederationSigningKeyError:
        return False
    mac_key = _derive_subkey(root_secret, info=_MAC_KEY_INFO)
    actual_hex = hmac.new(
        mac_key, _row_mac_payload(kid, status, public_jwk), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(actual_hex, expected_hex)


def require_authentic_row(
    row: LLMFederationSigningKey, *, keyring: FederationWrappingKeyring
) -> tuple[bytes, dict[str, str]]:
    """Verify ``row`` has key material and a valid MAC, or log and raise."""
    if (
        row.encrypted_private_key is None
        or row.public_jwk is None
        or not is_row_authentic(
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
    return row.encrypted_private_key, dict(row.public_jwk)
