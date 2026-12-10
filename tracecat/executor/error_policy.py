"""Pure error classification policy for executor activities."""

from __future__ import annotations

from cryptography.fernet import InvalidToken
from pydantic import ValidationError
from temporalio.exceptions import ApplicationError
from tracecat_ee.secrets.errors import SecretResolutionError
from tracecat_ee.tunnels.routing import TunnelRouteError

from tracecat import config
from tracecat.db.exceptions import DatabasePoolAcquisitionOrderError
from tracecat.exceptions import (
    EntitlementRequired,
    ExecutionError,
    LoopExecutionError,
    ScopeDeniedError,
    TracecatException,
    TracecatExpressionError,
)
from tracecat.executor.registry_artifacts import (
    RegistryArtifactCacheCapacityError,
    RegistryArtifactCacheLeaseContentionError,
    RegistryArtifactExtractionError,
)
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    TracecatRuntimeError,
    select_error_classification,
)
from tracecat.sandbox.exceptions import (
    SandboxInfrastructureError,
    SandboxWorkloadError,
    sandbox_resource_limit_message,
)
from tracecat.sandbox.types import SandboxErrorCode
from tracecat.secrets.enums import SecretResolutionErrorCode
from tracecat.storage.utils import is_retryable_storage_transport_error
from tracecat.temporal.errors import (
    extract_error_classification,
    iter_error_chain,
)
from tracecat.temporal.exceptions import UserError


def chained_error_classification(
    error: BaseException,
) -> RuntimeErrorClassification | None:
    """Extract preserved metadata or classify a known failure before dropping its chain.

    The returned message must be sanitized before attaching it to a new error.
    Unknown failures return None so each boundary keeps its existing fallback.

    ``RegistryArtifactCacheLeaseContentionError`` subclasses
    ``RegistryArtifactCacheCapacityError``, so it must be matched first.
    """
    for cause in iter_error_chain(error):
        if isinstance(cause, TracecatRuntimeError):
            return cause.classification
        if isinstance(cause, ExecutionError) and cause.classification is not None:
            return cause.classification
        if isinstance(cause, EntitlementRequired):
            return RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.TENANT_ENTITLEMENT_DENIED,
                message=str(cause),
                retry_disposition=RetryDisposition.NON_RETRYABLE,
                cause=cause,
            )
        if isinstance(cause, RegistryArtifactCacheLeaseContentionError):
            return RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_REGISTRY_LEASE_CONTENTION,
                message="Tracecat executor capacity is temporarily unavailable",
                retry_disposition=RetryDisposition.RETRYABLE,
                cause=cause,
            )
        if isinstance(cause, RegistryArtifactCacheCapacityError):
            return RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_REGISTRY_CAPACITY_EXHAUSTED,
                message="Tracecat executor artifact capacity is exhausted",
                retry_disposition=RetryDisposition.NON_RETRYABLE,
                cause=cause,
            )
        if isinstance(cause, RegistryArtifactExtractionError):
            return RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_REGISTRY_EXTRACTION_FAILED,
                message="Tracecat could not load the action runtime",
                retry_disposition=RetryDisposition.NON_RETRYABLE,
                cause=cause,
            )
        if isinstance(cause, SandboxInfrastructureError):
            return RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED,
                message="Tracecat could not run the action sandbox",
                retry_disposition=RetryDisposition.RETRYABLE,
                cause=cause,
            )
        if isinstance(cause, SandboxWorkloadError):
            if cause.error_code is SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED:
                # A published cap the workload exceeded is the caller's to fix,
                # and a second attempt hits the same cap deterministically.
                return RuntimeErrorClassification.user(
                    kind=RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED,
                    message=sandbox_resource_limit_message(
                        memory_mb=config.TRACECAT__SANDBOX_DEFAULT_MEMORY_MB,
                        memory_env_var="TRACECAT__SANDBOX_DEFAULT_MEMORY_MB",
                    ),
                    retry_disposition=RetryDisposition.NON_RETRYABLE,
                    cause=cause,
                )
            return RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
                message="The action sandbox workload stopped before producing a result",
                retry_disposition=(
                    RetryDisposition.RETRYABLE
                    if cause.error_code is SandboxErrorCode.TIMEOUT
                    else RetryDisposition.NON_RETRYABLE
                ),
                cause=cause,
            )
    return None


def _execution_error_classification(
    error: ExecutionError,
) -> RuntimeErrorClassification:
    """Classify one executor invocation failure."""
    return chained_error_classification(error) or RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
        message=str(error),
        retry_disposition=RetryDisposition.RETRYABLE,
        cause=error,
    )


def _loop_error_classification(
    error: LoopExecutionError,
) -> RuntimeErrorClassification:
    """Select ownership separately from aggregate loop retryability.

    A retry re-executes the entire for-each batch, so every failed iteration must
    be retryable before the aggregate may be retried. Ownership remains selected
    independently, with platform failures taking precedence for attribution.
    """
    candidates = tuple(
        _execution_error_classification(loop_error) for loop_error in error.loop_errors
    )
    if not candidates:
        return RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
            message=str(error),
            retry_disposition=RetryDisposition.RETRYABLE,
            cause=error,
        )

    selected = select_error_classification(candidates)
    aggregate_retry = (
        RetryDisposition.RETRYABLE
        if all(
            candidate.retry_disposition is RetryDisposition.RETRYABLE
            for candidate in candidates
        )
        else RetryDisposition.NON_RETRYABLE
    )
    return selected.model_copy(update={"retry_disposition": aggregate_retry})


def _application_error_classification(
    error: ApplicationError,
) -> RuntimeErrorClassification:
    """Preserve explicit Temporal classification or adapt its stable flags."""
    if classification := extract_error_classification(error):
        return classification

    retry_disposition = (
        RetryDisposition.NON_RETRYABLE
        if error.non_retryable
        else RetryDisposition.RETRYABLE
    )
    if UserError.matches(error):
        return RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
            message=error.message or "The action failed",
            retry_disposition=retry_disposition,
            cause=error,
        )
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
        message="Tracecat could not execute the action",
        retry_disposition=retry_disposition,
        cause=error,
    )


def classify_execute_action_error(
    error: Exception,
    *,
    action_name: str,
) -> RuntimeErrorClassification:
    """Classify an action error without logging or other side effects."""
    if isinstance(error, ScopeDeniedError):
        return RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
            message=(
                f"Permission denied: missing scope(s) {error.missing_scopes} "
                f"to execute action '{action_name}'"
            ),
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=error,
        )
    if isinstance(error, EntitlementRequired):
        return RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.TENANT_ENTITLEMENT_DENIED,
            message=str(error),
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=error,
        )
    if isinstance(error, TracecatExpressionError):
        return RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.WORKFLOW_EXPRESSION_INVALID,
            message="The workflow expression could not be evaluated",
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=error,
        )
    if isinstance(error, ExecutionError):
        return _execution_error_classification(error)
    if isinstance(error, LoopExecutionError):
        return _loop_error_classification(error)
    if isinstance(error, ApplicationError):
        return _application_error_classification(error)
    return chained_error_classification(error) or RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
        message="Tracecat could not execute the action",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
        cause=error,
    )


# Explicit permanent external-secret failure codes (mirrors agent prep policy).
# Unmapped, new, or ambiguous codes (e.g. ASSUME_ROLE_FAILED, AUTH_FAILED,
# UNKNOWN) are treated as retryable platform I/O failures.
_PERMANENT_SECRET_RESOLUTION_ERROR_CODES = frozenset(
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

_NON_PLATFORM_PREPARE_EXCEPTIONS: tuple[type[Exception], ...] = (
    TracecatException,
    ValidationError,
    InvalidToken,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    LookupError,
    DatabasePoolAcquisitionOrderError,
)


def classify_prepare_shared_context_error(
    error: Exception,
) -> RuntimeErrorClassification | None:
    """Classify platform I/O failures during action context preparation.

    Returns a retryable platform classification for transient I/O faults (DB,
    pool, network, external secret store transport, AWS STS transport, or tunnel
    gateway DNS lookup), and ``None`` for user, configuration, validation, or
    already-classified errors so they keep their existing failure behavior.
    """
    if chained_error_classification(error) is not None:
        return None
    if isinstance(error, SecretResolutionError):
        if error.code in _PERMANENT_SECRET_RESOLUTION_ERROR_CODES:
            return None
        return RuntimeErrorClassification.platform(
            kind=RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED,
            message="Tracecat could not prepare the action context",
            retry_disposition=RetryDisposition.RETRYABLE,
            cause=error,
        )
    if isinstance(error, TunnelRouteError):
        if isinstance(error.__cause__, OSError):
            return RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED,
                message="Tracecat could not prepare the action context",
                retry_disposition=RetryDisposition.RETRYABLE,
                cause=error,
            )
        return None
    if isinstance(error, _NON_PLATFORM_PREPARE_EXCEPTIONS):
        return None
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED,
        message="Tracecat could not prepare the action context",
        retry_disposition=RetryDisposition.RETRYABLE,
        cause=error,
    )


def executor_backend_initialization_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify an executor backend initialization failure."""
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.EXECUTOR_BACKEND_INITIALIZATION_FAILED,
        message="Tracecat could not initialize the action executor",
        retry_disposition=RetryDisposition.RETRYABLE,
        cause=error,
    )


def result_persistence_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify a failure while persisting an action result."""
    transport_failure = is_retryable_storage_transport_error(error)
    return RuntimeErrorClassification.platform(
        kind=(
            RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
            if transport_failure
            else RuntimeErrorKind.RUNTIME_UNCLASSIFIED
        ),
        message="Tracecat could not persist the action result",
        # Preserve today's effective fail-fast behavior. Retry policy changes
        # are intentionally handled separately from attribution.
        retry_disposition=RetryDisposition.NON_RETRYABLE,
        cause=error,
    )
