"""Pure error classification policy for executor activities."""

from __future__ import annotations

import socket
import ssl
from dataclasses import dataclass

import aiohttp
import httpx
from botocore.exceptions import (
    ConnectionError as BotoConnectionError,
)
from botocore.exceptions import (
    HTTPClientError as BotoHTTPClientError,
)
from botocore.exceptions import (
    IncompleteReadError as BotoIncompleteReadError,
)
from botocore.exceptions import (
    SSLError as BotoSSLError,
)
from temporalio.exceptions import ApplicationError
from tracecat_ee.secrets.errors import SecretResolutionError
from tracecat_ee.tunnels.routing import TunnelRouteError

from tracecat import config
from tracecat.exceptions import (
    EntitlementRequired,
    ExecutionError,
    LoopExecutionError,
    ScopeDeniedError,
    TracecatExpressionError,
)
from tracecat.executor.platform_errors import is_transient_db_error
from tracecat.executor.registry_artifacts import (
    RegistryArtifactCacheCapacityError,
    RegistryArtifactCacheLeaseContentionError,
    RegistryArtifactExtractionError,
    RegistryArtifactUriError,
)
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    RuntimeErrorOwner,
    TracecatRuntimeError,
    select_error_classification,
)
from tracecat.sandbox.exceptions import (
    SandboxInfrastructureError,
    SandboxWorkloadError,
    sandbox_resource_limit_message,
)
from tracecat.sandbox.types import SandboxErrorCode
from tracecat.secrets.common import MaskTraversalLimitError
from tracecat.secrets.enums import is_transient_action_secret_resolution_error
from tracecat.storage.utils import is_retryable_storage_transport_error
from tracecat.temporal.errors import (
    extract_error_classification,
    iter_error_chain,
)
from tracecat.temporal.exceptions import UserError


@dataclass(frozen=True, slots=True)
class ActionErrorDecision:
    """Classified action error together with its X1 retry-budget ownership.

    ``classification`` preserves platform-first ownership for attribution and
    alerting. ``charges_user_retry_budget`` is True only for retryable failures
    that include a user-owned failure (including mixed ``for_each`` batches with
    both a retryable user error and a retryable platform error), so mixed
    batches cannot loop forever under uncapped platform retries without
    charging the action's user retry budget.
    """

    classification: RuntimeErrorClassification
    charges_user_retry_budget: bool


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
        if isinstance(cause, RegistryArtifactUriError):
            return RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_REGISTRY_ARTIFACT_UNAVAILABLE,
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
        if isinstance(cause, MaskTraversalLimitError):
            return RuntimeErrorClassification.user(
                kind=RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED,
                message=str(cause),
                retry_disposition=RetryDisposition.NON_RETRYABLE,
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


def _loop_error_decision(
    error: LoopExecutionError,
) -> ActionErrorDecision:
    """Select ownership separately from aggregate retryability and user budget.

    A retry re-executes the entire for-each batch, so every failed iteration must
    be retryable before the aggregate may be retried. Ownership remains selected
    independently, with platform failures taking precedence for attribution.
    When a retryable batch contains any user-owned failure alongside platform
    failures, ``charges_user_retry_budget`` is True so X1 bounds retries by the
    action's user retry budget instead of looping forever under platform retry.
    """
    candidates = tuple(
        _execution_error_classification(loop_error) for loop_error in error.loop_errors
    )
    if not candidates:
        classification = RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
            message=str(error),
            retry_disposition=RetryDisposition.RETRYABLE,
            cause=error,
        )
        return ActionErrorDecision(
            classification=classification,
            charges_user_retry_budget=True,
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
    classification = selected.model_copy(update={"retry_disposition": aggregate_retry})
    has_user_failure = any(
        candidate.owner is RuntimeErrorOwner.USER for candidate in candidates
    )
    return ActionErrorDecision(
        classification=classification,
        charges_user_retry_budget=(
            aggregate_retry is RetryDisposition.RETRYABLE and has_user_failure
        ),
    )


def _loop_error_classification(
    error: LoopExecutionError,
) -> RuntimeErrorClassification:
    return _loop_error_decision(error).classification


def _application_error_classification(
    error: ApplicationError,
    *,
    allow_unclassified_platform_retry: bool = False,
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
    # Under uncapped platform retry (X1), never retry unclassified platform
    # ApplicationErrors indefinitely; callers with retryable platform failures
    # must attach an explicit RuntimeErrorClassification. Under legacy capped
    # activity retries, preserve the incoming non_retryable flag.
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
        message="Tracecat could not execute the action",
        retry_disposition=(
            retry_disposition
            if allow_unclassified_platform_retry
            else RetryDisposition.NON_RETRYABLE
        ),
        cause=error,
    )


def classify_execute_action_decision(
    error: Exception,
    *,
    action_name: str,
    allow_unclassified_platform_retry: bool = False,
) -> ActionErrorDecision:
    """Classify an action error and determine whether retries charge user budget."""
    if isinstance(error, LoopExecutionError):
        return _loop_error_decision(error)
    classification = classify_execute_action_error(
        error,
        action_name=action_name,
        allow_unclassified_platform_retry=allow_unclassified_platform_retry,
    )
    return ActionErrorDecision(
        classification=classification,
        charges_user_retry_budget=(
            classification.retry_disposition is RetryDisposition.RETRYABLE
            and classification.owner is RuntimeErrorOwner.USER
        ),
    )


def classify_execute_action_error(
    error: Exception,
    *,
    action_name: str,
    allow_unclassified_platform_retry: bool = False,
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
        return _application_error_classification(
            error,
            allow_unclassified_platform_retry=allow_unclassified_platform_retry,
        )
    return chained_error_classification(error) or RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
        message="Tracecat could not execute the action",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
        cause=error,
    )


# Explicit platform transport/connection exception types that may escape
# prefetch_lock or resolve_shared_action_context during a transient dependency
# outage (cloud IAM/STS, network/HTTP transport). Database/pool errors are
# checked via ``is_transient_db_error``; non-transport SDK/client errors,
# SQL/data/schema bugs, and local filesystem errors fall through to None so
# they fail fast instead of looping forever.
_PLATFORM_PREPARE_IO_EXCEPTIONS: tuple[type[Exception], ...] = (
    BotoConnectionError,
    BotoHTTPClientError,
    BotoIncompleteReadError,
    aiohttp.ClientConnectionError,
    aiohttp.ClientPayloadError,
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.ProxyError,
    httpx.RemoteProtocolError,
    ConnectionError,
    TimeoutError,
    socket.gaierror,
)


def _is_certificate_verification_error(error: BaseException) -> bool:
    """Return True for deterministic TLS certificate-verification failures."""
    seen: set[int] = set()
    stack: list[BaseException] = [error]
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if isinstance(
            current,
            (ssl.SSLCertVerificationError, aiohttp.ClientConnectorCertificateError),
        ):
            return True
        if isinstance(current, BotoSSLError):
            inner = current.kwargs.get("error")
            if isinstance(inner, BaseException):
                stack.append(inner)
        for child in (current.__cause__, current.__context__):
            if child is not None:
                stack.append(child)
        for arg in current.args:
            if isinstance(arg, BaseException):
                stack.append(arg)
    return False


def _is_retryable_prepare_io_error(error: Exception, *, attempt: int = 1) -> bool:
    """Return True for allowlisted transient prepare-stage platform I/O failures."""
    if _is_certificate_verification_error(error):
        return False
    if isinstance(error, SecretResolutionError):
        return is_transient_action_secret_resolution_error(
            error.code, error.vendor_code, attempt=attempt
        )
    if isinstance(error, TunnelRouteError):
        return isinstance(error.__cause__, OSError)
    if is_transient_db_error(error):
        return True
    return isinstance(error, _PLATFORM_PREPARE_IO_EXCEPTIONS)


def classify_prepare_shared_context_error(
    error: Exception,
    *,
    attempt: int = 1,
) -> RuntimeErrorClassification | None:
    """Classify platform I/O failures during action context preparation.

    Returns a retryable platform classification only for explicit transient
    transport/connection types (DB/pool connection, provably transient external
    secret store outages, HTTP/STS/tunnel transport errors). All other failures
    return None so they remain non-retryable or user-owned.
    """
    if chained_error_classification(error) is not None:
        return None
    if not _is_retryable_prepare_io_error(error, attempt=attempt):
        return None
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED,
        message="Tracecat could not prepare the action context",
        retry_disposition=RetryDisposition.RETRYABLE,
        cause=error,
    )


_RETRYABLE_BACKEND_INIT_EXCEPTIONS: tuple[type[Exception], ...] = (
    ConnectionError,
    TimeoutError,
)


def executor_backend_initialization_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify an executor backend initialization failure.

    Deterministic startup/configuration errors (uninitialized backend, unknown
    backend type, invalid config) fail fast as ``NON_RETRYABLE`` so they cannot
    loop forever under uncapped platform retries. Only explicit transient
    connection/timeout errors are ``RETRYABLE``.
    """
    retryable = isinstance(error, _RETRYABLE_BACKEND_INIT_EXCEPTIONS)
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.EXECUTOR_BACKEND_INITIALIZATION_FAILED,
        message="Tracecat could not initialize the action executor",
        retry_disposition=(
            RetryDisposition.RETRYABLE if retryable else RetryDisposition.NON_RETRYABLE
        ),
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


def deferred_result_persistence_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify a failure inside the write-only persist_action_result_activity.

    Because this activity never re-runs the action, transient storage transport
    errors are safely RETRYABLE indefinitely; non-transport errors fail fast.
    """
    transport_failure = is_retryable_storage_transport_error(error)
    return RuntimeErrorClassification.platform(
        kind=(
            RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
            if transport_failure
            else RuntimeErrorKind.RUNTIME_UNCLASSIFIED
        ),
        message="Tracecat could not persist the action result",
        retry_disposition=(
            RetryDisposition.RETRYABLE
            if transport_failure
            else RetryDisposition.NON_RETRYABLE
        ),
        cause=error,
    )
