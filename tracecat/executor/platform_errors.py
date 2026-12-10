"""Typed platform errors raised at Tracecat-owned infrastructure call sites.

Boundary rule: invoke and activity error policies never inspect third-party
exception types (botocore, httpx, aiohttp, SQLAlchemy, OSError). Each
Tracecat-owned infrastructure call wraps its own transport or host failures
here so action-authored exceptions stay user-owned.
"""

from __future__ import annotations

import socket

import asyncpg
from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
)
from sqlalchemy.exc import (
    InterfaceError as SQLAlchemyInterfaceError,
)
from sqlalchemy.exc import (
    TimeoutError as SQLAlchemyTimeoutError,
)

from tracecat.db.errors import is_connection_lost
from tracecat.db.exceptions import (
    AuthPoolExhaustedError,
    DatabaseCredentialUnavailableError,
    TenantBusyError,
)
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    TracecatRuntimeError,
)

_TRANSIENT_DB_ERRORS: tuple[type[BaseException], ...] = (
    SQLAlchemyInterfaceError,
    SQLAlchemyTimeoutError,
    DisconnectionError,
    asyncpg.PostgresConnectionError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
    asyncpg.InterfaceError,
    asyncpg.InternalClientError,
    AuthPoolExhaustedError,
    DatabaseCredentialUnavailableError,
    TenantBusyError,
    ConnectionError,
    TimeoutError,
    socket.gaierror,
)


class PlatformDatabaseUnavailableError(TracecatRuntimeError):
    """Transient database or pool failure in a Tracecat-owned executor call."""

    def __init__(self, *, cause: BaseException | None = None) -> None:
        super().__init__(
            RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED,
                message="Tracecat could not prepare the action context",
                retry_disposition=RetryDisposition.RETRYABLE,
                cause=cause,
            )
        )


class PlatformConfigurationError(TracecatRuntimeError):
    """Required platform configuration or service credential is missing."""

    def __init__(
        self,
        message: str = "Tracecat executor is misconfigured",
        *,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED,
                message=message,
                retry_disposition=RetryDisposition.NON_RETRYABLE,
                cause=cause,
            )
        )


class RegistryArtifactLoadError(TracecatRuntimeError):
    """Platform failure downloading or materializing a registry artifact."""

    def __init__(
        self,
        message: str = "Tracecat could not load the action runtime",
        *,
        retryable: bool,
        cause: BaseException | None = None,
    ) -> None:
        self.retryable = retryable
        super().__init__(
            RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_REGISTRY_ARTIFACT_UNAVAILABLE,
                message=message,
                retry_disposition=(
                    RetryDisposition.RETRYABLE
                    if retryable
                    else RetryDisposition.NON_RETRYABLE
                ),
                cause=cause,
            )
        )


class ActionGatewayUnavailableError(TracecatRuntimeError):
    """Executor-local Action Gateway was unreachable or returned a platform 5xx."""

    def __init__(self, *, cause: BaseException | None = None) -> None:
        super().__init__(
            RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_ACTION_GATEWAY_UNAVAILABLE,
                message="Tracecat internal action gateway is temporarily unavailable",
                retry_disposition=RetryDisposition.RETRYABLE,
                cause=cause,
            )
        )


def is_transient_db_error(error: BaseException) -> bool:
    """Return True when ``error`` indicates a transient DB or pool outage.

    Intended strictly for Tracecat-owned database call sites. Deterministic
    SQL/schema bugs (``IntegrityError``, ``ProgrammingError``, ``DataError``)
    and driver configuration errors (``asyncpg.ClientConfigurationError``)
    return False.
    """
    if isinstance(error, asyncpg.ClientConfigurationError):
        return False
    if is_connection_lost(error):
        return True
    if isinstance(error, DBAPIError):
        orig = error.orig
        if isinstance(orig, asyncpg.ClientConfigurationError):
            return False
        if isinstance(orig, _TRANSIENT_DB_ERRORS):
            return True
    return isinstance(error, _TRANSIENT_DB_ERRORS)


def raise_if_transient_db_error(error: Exception) -> None:
    """Re-raise a transient DB/pool outage as ``PlatformDatabaseUnavailableError``."""
    if is_transient_db_error(error):
        raise PlatformDatabaseUnavailableError(cause=error) from error
