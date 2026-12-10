"""Typed accessors for required platform secrets.

Each function reads the config value and raises ValueError if empty/unset.
Use these at the point of use instead of reading config.* directly.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from typing import Any

import jwt
from opentelemetry import metrics

from tracecat import config
from tracecat.logger import logger

_METER = metrics.get_meter("tracecat.auth")
_PREVIOUS_SERVICE_KEY_VERIFICATIONS = _METER.create_counter(
    "tracecat.auth.service_previous_key.verifications",
    description=(
        "Service header and JWT verifications matched by a previous service key."
    ),
)


def get_user_auth_secret() -> str:
    """Get USER_AUTH_SECRET. Raises ValueError if not set."""
    if not config.USER_AUTH_SECRET:
        raise ValueError("USER_AUTH_SECRET is not set")
    return config.USER_AUTH_SECRET


def get_db_encryption_key() -> str:
    """Get TRACECAT__DB_ENCRYPTION_KEY. Raises ValueError if not set."""
    if not config.TRACECAT__DB_ENCRYPTION_KEY:
        raise ValueError("TRACECAT__DB_ENCRYPTION_KEY is not set")
    return config.TRACECAT__DB_ENCRYPTION_KEY


def get_signing_secret() -> str:
    """Get TRACECAT__SIGNING_SECRET. Raises ValueError if not set."""
    if not config.TRACECAT__SIGNING_SECRET:
        raise ValueError("TRACECAT__SIGNING_SECRET is not set")
    return config.TRACECAT__SIGNING_SECRET


def get_service_key() -> str:
    """Get TRACECAT__SERVICE_KEY. Raises ValueError if not set."""
    if not config.TRACECAT__SERVICE_KEY:
        raise ValueError("TRACECAT__SERVICE_KEY is not set")
    return config.TRACECAT__SERVICE_KEY


def get_service_keys() -> tuple[str, ...]:
    """Get active and previous service keys for verification, primary first.

    Blank or whitespace-only entries and duplicates are ignored. Raises
    ValueError if TRACECAT__SERVICE_KEY is not set.
    """
    primary = get_service_key()
    keys = [primary]
    seen = {primary}
    for raw in config.TRACECAT__SERVICE_PREVIOUS_KEYS:
        if (candidate := raw.strip()) and candidate not in seen:
            keys.append(candidate)
            seen.add(candidate)
    return tuple(keys)


def verify_service_key(candidate: str) -> bool:
    """Return True if candidate matches any configured service key.

    Compares candidate against every configured key in constant time without
    early exit. Raises ValueError if TRACECAT__SERVICE_KEY is not set.
    """
    candidate_bytes = candidate.encode("utf-8")
    matched_primary = False
    matched_previous = False
    for index, key in enumerate(get_service_keys()):
        is_match = secrets.compare_digest(candidate_bytes, key.encode("utf-8"))
        if index == 0:
            matched_primary = is_match
        else:
            matched_previous |= is_match
    if matched_previous and not matched_primary:
        _PREVIOUS_SERVICE_KEY_VERIFICATIONS.add(1, {"surface": "header"})
        logger.warning("Verified service header using previous service key")
    return matched_primary or matched_previous


def decode_service_jwt(
    token: str,
    *,
    audience: str,
    issuer: str,
    required_claims: Sequence[str],
) -> dict[str, Any]:
    """Decode and verify a service-signed HS256 JWT against active and previous keys.

    Tries the primary service key first and retries previous keys only on
    ``jwt.InvalidSignatureError``. Expired, bad-audience, bad-issuer, and
    malformed tokens fail immediately with their original PyJWT error.
    """
    keys = get_service_keys()
    for index, key in enumerate(keys):
        try:
            payload = jwt.decode(
                token,
                key,
                algorithms=["HS256"],
                audience=audience,
                issuer=issuer,
                options={"require": list(required_claims)},
            )
        except jwt.InvalidSignatureError:
            if index == len(keys) - 1:
                raise
        else:
            if index > 0:
                _PREVIOUS_SERVICE_KEY_VERIFICATIONS.add(
                    1,
                    {
                        "surface": "jwt",
                        "audience": audience,
                        "issuer": issuer,
                    },
                )
                logger.warning(
                    "Verified service JWT using previous service key",
                    audience=audience,
                    issuer=issuer,
                )
            return payload
    raise RuntimeError(
        "Unreachable: get_service_keys() always returns at least one key"
    )
