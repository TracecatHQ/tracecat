from enum import StrEnum


class SecretType(StrEnum):
    """The type of a secret."""

    CUSTOM = "custom"
    SSH_KEY = "ssh_key"
    MTLS = "mtls"
    CA_CERT = "ca_cert"
    GITHUB_APP = "github_app"


class SecretSource(StrEnum):
    """Where a workspace secret's values live.

    Every external member has the same value as its store's
    :class:`SecretStoreProvider`, so rows, API responses and synced YAML name
    the provider.
    """

    LOCAL = "local"
    AWS_SECRETS_MANAGER = "aws_secrets_manager"
    BITWARDEN_SECRETS_MANAGER = "bitwarden_secrets_manager"
    AZURE_KEY_VAULT = "azure_key_vault"


def is_external_source(source: str | None) -> bool:
    """Whether a ``secret.source`` value names an external store provider."""
    return (source or SecretSource.LOCAL) != SecretSource.LOCAL


class SecretStoreProvider(StrEnum):
    """Supported external secret store providers."""

    AWS_SECRETS_MANAGER = "aws_secrets_manager"
    BITWARDEN_SECRETS_MANAGER = "bitwarden_secrets_manager"
    AZURE_KEY_VAULT = "azure_key_vault"


class SecretMappingMode(StrEnum):
    """How an external secret value maps onto declared secret keys."""

    WHOLE_STRING = "whole_string"
    JSON = "json"


class SecretResolutionErrorCode(StrEnum):
    """Sanitized failure classes for external secret resolution.

    Values appear in API responses and the generated client, so existing
    members are never renamed or merged; providers add codes instead.
    """

    STORE_DISABLED = "store_disabled"
    STORE_NOT_AUTHORIZED = "store_not_authorized"
    ASSUME_ROLE_FAILED = "assume_role_failed"
    ACCESS_DENIED = "access_denied"
    NOT_FOUND = "not_found"
    DECRYPTION_FAILED = "decryption_failed"
    THROTTLED = "throttled"
    TIMEOUT = "timeout"
    BINARY_VALUE = "binary_value"
    MALFORMED_JSON = "malformed_json"
    MISSING_FIELD = "missing_field"
    NON_STRING_FIELD = "non_string_field"
    INVALID_MAPPING = "invalid_mapping"
    REGION_MISMATCH = "region_mismatch"
    UNKNOWN = "unknown"
    AUTH_FAILED = "auth_failed"
    UNAVAILABLE = "unavailable"
    INVALID_REFERENCE = "invalid_reference"
    CREDENTIAL_MISSING = "credential_missing"


# Codes that unambiguously indicate a transient external-store outage or
# rate-limit. Uncapped platform-retry action preparation only retries codes
# listed here (so new transient codes must be added explicitly) and fails fast
# on revoked/invalid tenant credentials (AUTH_FAILED, ASSUME_ROLE_FAILED) and
# unclassified errors (UNKNOWN).
TRANSIENT_SECRET_RESOLUTION_ERROR_CODES: frozenset[SecretResolutionErrorCode] = (
    frozenset(
        {
            SecretResolutionErrorCode.THROTTLED,
            SecretResolutionErrorCode.TIMEOUT,
            SecretResolutionErrorCode.UNAVAILABLE,
        }
    )
)

# Vendor codes emitted under UNAVAILABLE that reflect customer secret-store
# configuration errors or deterministic child-process failures rather than a
# transient provider outage. Never retried indefinitely under maximum_attempts=0.
_NON_RETRYABLE_ACTION_UNAVAILABLE_VENDOR_CODES: frozenset[str] = frozenset(
    {
        "dns_failed",
        "server_not_public",
        "builder_error",
        "spawn_failed",
        "unparseable",
        "missing_result",
        "fatal",
    }
)

# Ambiguous transport/spawn failures that may be either a transient blip or a
# misconfigured self-hosted endpoint; cap retries so they never loop forever.
_BOUNDED_TRANSIENT_ACTION_UNAVAILABLE_VENDOR_CODES: frozenset[str] = frozenset(
    {
        "connection",
        "spawn_transient",
    }
)

MAX_BOUNDED_ACTION_SECRET_RESOLUTION_ATTEMPTS: int = 5


def is_transient_action_secret_resolution_error(
    code: SecretResolutionErrorCode,
    vendor_code: str | None = None,
    *,
    attempt: int = 1,
) -> bool:
    """Return whether an external secret failure is safely retryable in action prepare."""
    if code not in TRANSIENT_SECRET_RESOLUTION_ERROR_CODES:
        return False
    if code is SecretResolutionErrorCode.UNAVAILABLE and vendor_code is not None:
        if (
            vendor_code in _NON_RETRYABLE_ACTION_UNAVAILABLE_VENDOR_CODES
            or vendor_code.startswith("exit_")
        ):
            return False
        if vendor_code in _BOUNDED_TRANSIENT_ACTION_UNAVAILABLE_VENDOR_CODES:
            return attempt < MAX_BOUNDED_ACTION_SECRET_RESOLUTION_ATTEMPTS
    return True


class SecretResolutionRetryClass(StrEnum):
    """How uncapped platform-retry callers should treat a secret resolution failure."""

    USER_PERMANENT = "user_permanent"
    PLATFORM_PERMANENT = "platform_permanent"
    BOUNDED_TRANSIENT = "bounded_transient"
    TRANSIENT = "transient"


# Codes that deterministically indicate a caller/tenant configuration or secret
# definition error rather than a transient provider outage.
PERMANENT_SECRET_RESOLUTION_ERROR_CODES: frozenset[SecretResolutionErrorCode] = (
    frozenset(
        {
            SecretResolutionErrorCode.STORE_DISABLED,
            SecretResolutionErrorCode.STORE_NOT_AUTHORIZED,
            SecretResolutionErrorCode.ACCESS_DENIED,
            SecretResolutionErrorCode.NOT_FOUND,
            SecretResolutionErrorCode.DECRYPTION_FAILED,
            SecretResolutionErrorCode.BINARY_VALUE,
            SecretResolutionErrorCode.MALFORMED_JSON,
            SecretResolutionErrorCode.MISSING_FIELD,
            SecretResolutionErrorCode.NON_STRING_FIELD,
            SecretResolutionErrorCode.INVALID_MAPPING,
            SecretResolutionErrorCode.REGION_MISMATCH,
            SecretResolutionErrorCode.INVALID_REFERENCE,
            SecretResolutionErrorCode.CREDENTIAL_MISSING,
        }
    )
)

# Provider vendor codes emitted under ``UNAVAILABLE`` that are deterministic
# customer configuration errors (bad vault host, non-public self-hosted server,
# invalid server URL).
_UNAVAILABLE_USER_PERMANENT_VENDOR_CODES: frozenset[str] = frozenset(
    {
        "dns_failed",
        "server_not_public",
        "builder_error",
    }
)

# Provider vendor codes emitted under ``UNAVAILABLE`` that reflect deterministic
# local child-process failures rather than transient upstream outages.
_UNAVAILABLE_PLATFORM_PERMANENT_VENDOR_CODES: frozenset[str] = frozenset(
    {
        "spawn_failed",
        "unparseable",
        "missing_result",
    }
)

# Provider vendor codes emitted under ``UNAVAILABLE`` that could be transient
# (connection refused/timeout, child crash/panic) but must stay bounded so a
# broken firewall or crashing binary cannot loop forever under uncapped retries.
_UNAVAILABLE_BOUNDED_TRANSIENT_VENDOR_CODES: frozenset[str] = frozenset(
    {
        "connection",
        "fatal",
        "spawn_transient",
    }
)


# Error codes that mix permanent credential/trust-policy mistakes with transient
# upstream auth/STS blips: retry briefly, then stop instead of looping forever.
_BOUNDED_TRANSIENT_SECRET_RESOLUTION_ERROR_CODES: frozenset[
    SecretResolutionErrorCode
] = frozenset(
    {
        SecretResolutionErrorCode.AUTH_FAILED,
        SecretResolutionErrorCode.ASSUME_ROLE_FAILED,
    }
)


def classify_secret_resolution_retry(
    code: SecretResolutionErrorCode,
    vendor_code: str | None = None,
) -> SecretResolutionRetryClass:
    """Classify an external secret resolution error for platform-retry callers."""
    if code in PERMANENT_SECRET_RESOLUTION_ERROR_CODES:
        return SecretResolutionRetryClass.USER_PERMANENT
    if code in _BOUNDED_TRANSIENT_SECRET_RESOLUTION_ERROR_CODES:
        return SecretResolutionRetryClass.BOUNDED_TRANSIENT
    if code is SecretResolutionErrorCode.UNAVAILABLE and vendor_code is not None:
        if vendor_code in _UNAVAILABLE_USER_PERMANENT_VENDOR_CODES:
            return SecretResolutionRetryClass.USER_PERMANENT
        if vendor_code in _UNAVAILABLE_PLATFORM_PERMANENT_VENDOR_CODES:
            return SecretResolutionRetryClass.PLATFORM_PERMANENT
        if vendor_code in _UNAVAILABLE_BOUNDED_TRANSIENT_VENDOR_CODES or (
            vendor_code.startswith("exit_")
        ):
            return SecretResolutionRetryClass.BOUNDED_TRANSIENT
    return SecretResolutionRetryClass.TRANSIENT
