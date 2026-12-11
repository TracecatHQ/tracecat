"""Focused tests for executor error classification policy."""

from __future__ import annotations

import asyncpg
import httpx
import pytest
from botocore.exceptions import EndpointConnectionError
from sqlalchemy.exc import OperationalError
from temporalio.exceptions import ApplicationError
from tracecat_ee.secrets.errors import SecretResolutionError
from tracecat_ee.tunnels.routing import TunnelRouteError

from tracecat.exceptions import (
    EntitlementRequired,
    ExecutionError,
    LoopExecutionError,
    TracecatExpressionError,
)
from tracecat.executor.error_policy import (
    classify_execute_action_decision,
    classify_execute_action_error,
    classify_prepare_shared_context_error,
    executor_backend_initialization_error_classification,
    result_persistence_error_classification,
)
from tracecat.executor.platform_errors import (
    ActionGatewayUnavailableError,
    PlatformConfigurationError,
    PlatformDatabaseUnavailableError,
    RegistryArtifactLoadError,
    is_transient_db_error,
)
from tracecat.executor.registry_artifacts import (
    RegistryArtifactCacheLeaseContentionError,
    RegistryArtifactUriError,
)
from tracecat.executor.schemas import ExecutorActionErrorInfo
from tracecat.expressions.eval import get_iterables_from_expression
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.sandbox.exceptions import (
    SandboxWorkloadError,
    raise_for_sandbox_error_code,
)
from tracecat.sandbox.types import SandboxErrorCode
from tracecat.secrets.enums import SecretResolutionErrorCode
from tracecat.temporal.exceptions import UserError


def _iteration_error(cause: Exception, *, index: int) -> ExecutionError:
    error = ExecutionError(
        info=ExecutorActionErrorInfo(
            type=type(cause).__name__,
            message="masked loop error",
            action_name="test_action",
            filename="<test>",
            function="test_function",
            loop_iteration=index,
        )
    )
    error.__cause__ = cause
    return error


def _lease_contention() -> RegistryArtifactCacheLeaseContentionError:
    return RegistryArtifactCacheLeaseContentionError(
        current_bytes=80,
        additional_bytes=30,
        max_bytes=100,
    )


def test_wrapped_entitlement_failure_is_non_retryable_user_error() -> None:
    cause = EntitlementRequired("synthetic_feature")

    result = classify_execute_action_error(
        _iteration_error(cause, index=0),
        action_name="test_action",
    )

    assert result.owner is RuntimeErrorOwner.USER
    assert result.kind is RuntimeErrorKind.TENANT_ENTITLEMENT_DENIED
    assert result.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert result.cause_type == "EntitlementRequired"


def test_raw_custom_action_exception_is_user_owned_action_failure() -> None:
    """A custom action bug is owned by its author, not platform operations."""
    cause = AttributeError("synthetic custom action failure")
    error = _iteration_error(cause, index=0)

    result = classify_execute_action_error(
        error,
        action_name="custom_actions.synthetic.fetch_data",
    )

    assert result.owner is RuntimeErrorOwner.USER
    assert result.kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    assert result.retry_disposition is RetryDisposition.RETRYABLE
    assert result.cause_type == "ExecutionError"


@pytest.mark.parametrize("platform_first", [True, False])
def test_mixed_loop_failure_is_platform_owned_but_non_retryable(
    platform_first: bool,
) -> None:
    """A non-retryable iteration prevents retrying the whole side-effecting batch."""
    platform_error = _iteration_error(_lease_contention(), index=0)
    workload_error = _iteration_error(
        SandboxWorkloadError(
            "synthetic workload diagnostic",
            error_code=SandboxErrorCode.POLICY_VIOLATION,
        ),
        index=1,
    )
    loop_errors = (
        [platform_error, workload_error]
        if platform_first
        else [workload_error, platform_error]
    )

    result = classify_execute_action_error(
        LoopExecutionError(loop_errors),
        action_name="test_action",
    )

    assert result.owner is RuntimeErrorOwner.PLATFORM
    assert result.kind is RuntimeErrorKind.EXECUTOR_REGISTRY_LEASE_CONTENTION
    assert result.retry_disposition is RetryDisposition.NON_RETRYABLE


def test_loop_retry_requires_every_failed_iteration_to_be_retryable() -> None:
    loop_error = LoopExecutionError(
        [
            _iteration_error(_lease_contention(), index=0),
            _iteration_error(
                SandboxWorkloadError(
                    "synthetic timeout diagnostic",
                    error_code=SandboxErrorCode.TIMEOUT,
                ),
                index=1,
            ),
        ]
    )

    result = classify_execute_action_error(
        loop_error,
        action_name="test_action",
    )

    assert result.owner is RuntimeErrorOwner.PLATFORM
    assert result.retry_disposition is RetryDisposition.RETRYABLE


def test_sandbox_resource_limit_gets_dedicated_user_owned_kind() -> None:
    """A workload that exceeded a published sandbox cap is the caller's to fix.

    Invariant: ``SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED`` maps to the
    dedicated ``sandbox.resource_limit_exceeded`` kind, stays user-owned, is
    never retried (the cap is deterministic), and names the memory env var.
    """
    workload_error = SandboxWorkloadError(
        "sandbox-controlled text",
        error_code=SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED,
    )

    classification = classify_execute_action_error(
        _iteration_error(workload_error, index=0),
        action_name="test_action",
    )

    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "SandboxWorkloadError"
    assert "TRACECAT__SANDBOX_DEFAULT_MEMORY_MB" in classification.message
    assert "sandbox-controlled text" not in classification.message


@pytest.mark.parametrize(
    ("error_code", "retry_disposition"),
    [
        (SandboxErrorCode.WORKLOAD_FAILURE, RetryDisposition.NON_RETRYABLE),
        (SandboxErrorCode.POLICY_VIOLATION, RetryDisposition.NON_RETRYABLE),
        (SandboxErrorCode.TIMEOUT, RetryDisposition.RETRYABLE),
    ],
)
def test_other_sandbox_workload_codes_keep_action_execution_failed(
    error_code: SandboxErrorCode,
    retry_disposition: RetryDisposition,
) -> None:
    """Invariant: only the resource-limit code leaves ``action.execution.failed``."""
    workload_error = SandboxWorkloadError("stopped", error_code=error_code)

    classification = classify_execute_action_error(
        _iteration_error(workload_error, index=0),
        action_name="test_action",
    )

    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED
    assert classification.retry_disposition is retry_disposition


def test_resource_limit_envelope_code_reaches_classification_without_text() -> None:
    """Invariant: the envelope's ``resource_limit_exceeded`` code alone drives it.

    ``raise_for_sandbox_error_code`` is the only bridge from a decoded sandbox
    result to the executor error chain, so the code it receives from an
    in-jail ``MemoryError`` envelope must survive as a typed exception.
    """
    with pytest.raises(SandboxWorkloadError) as excinfo:
        raise_for_sandbox_error_code(
            SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED,
            "MemoryError: script exceeded the sandbox memory limit",
        )

    assert excinfo.value.error_code is SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED
    classification = classify_execute_action_error(
        _iteration_error(excinfo.value, index=0),
        action_name="core.script.run_python",
    )
    assert classification.kind is RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED


def test_invalid_for_each_expression_is_user_owned_expression_error() -> None:
    with pytest.raises(TracecatExpressionError) as exc_info:
        get_iterables_from_expression(expr="${{ [1, 2] }}", operand={})

    result = classify_execute_action_error(exc_info.value, action_name="test_action")

    assert result.owner is RuntimeErrorOwner.USER
    assert result.kind is RuntimeErrorKind.WORKFLOW_EXPRESSION_INVALID
    assert result.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert result.cause_type == "TracecatExpressionError"


@pytest.mark.parametrize(
    ("error", "expected_kind", "expected_retry"),
    [
        pytest.param(
            PlatformDatabaseUnavailableError(cause=TimeoutError("pool")),
            RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED,
            RetryDisposition.RETRYABLE,
            id="platform-db",
        ),
        pytest.param(
            PlatformConfigurationError("missing service key"),
            RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED,
            RetryDisposition.NON_RETRYABLE,
            id="platform-config",
        ),
        pytest.param(
            RegistryArtifactLoadError(retryable=True),
            RuntimeErrorKind.EXECUTOR_REGISTRY_ARTIFACT_UNAVAILABLE,
            RetryDisposition.RETRYABLE,
            id="artifact-load-retryable",
        ),
        pytest.param(
            RegistryArtifactLoadError(retryable=False),
            RuntimeErrorKind.EXECUTOR_REGISTRY_ARTIFACT_UNAVAILABLE,
            RetryDisposition.NON_RETRYABLE,
            id="artifact-load-non-retryable",
        ),
        pytest.param(
            RegistryArtifactUriError("Invalid registry artifact URI"),
            RuntimeErrorKind.EXECUTOR_REGISTRY_ARTIFACT_UNAVAILABLE,
            RetryDisposition.NON_RETRYABLE,
            id="artifact-uri-error",
        ),
        pytest.param(
            ActionGatewayUnavailableError(),
            RuntimeErrorKind.EXECUTOR_ACTION_GATEWAY_UNAVAILABLE,
            RetryDisposition.RETRYABLE,
            id="action-gateway-unavailable",
        ),
    ],
)
def test_typed_platform_errors_classify_as_platform(
    error: Exception,
    expected_kind: RuntimeErrorKind,
    expected_retry: RetryDisposition,
) -> None:
    result = classify_execute_action_error(
        _iteration_error(error, index=0),
        action_name="core.noop",
    )

    assert result.owner is RuntimeErrorOwner.PLATFORM
    assert result.kind is expected_kind
    assert result.retry_disposition is expected_retry


@pytest.mark.parametrize(
    "third_party_error",
    [
        EndpointConnectionError(endpoint_url="https://example.invalid"),
        httpx.ConnectError("connect refused"),
        OSError("host io"),
    ],
    ids=["botocore", "httpx", "oserror"],
)
def test_third_party_exceptions_in_execution_error_stay_user_owned(
    third_party_error: Exception,
) -> None:
    """Boundary rule: invoke/activity policy never type-sniffs third-party exceptions."""
    result = classify_execute_action_error(
        _iteration_error(third_party_error, index=0),
        action_name="custom.action",
    )

    assert result.owner is RuntimeErrorOwner.USER
    assert result.kind is RuntimeErrorKind.ACTION_EXECUTION_FAILED


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        pytest.param(
            OperationalError(
                "SELECT 1", {}, asyncpg.ConnectionFailureError("lost conn")
            ),
            True,
            id="operational-wrapping-connection-failure",
        ),
        pytest.param(
            asyncpg.CannotConnectNowError("starting up"),
            True,
            id="cannot-connect-now",
        ),
        pytest.param(
            OperationalError(
                "SELECT 1", {}, asyncpg.InvalidPasswordError("bad password")
            ),
            False,
            id="operational-wrapping-invalid-password",
        ),
        pytest.param(
            asyncpg.QueryCanceledError("statement timeout"),
            False,
            id="query-canceled-statement-timeout",
        ),
    ],
)
def test_is_transient_db_error_excludes_auth_and_statement_timeouts(
    error: Exception,
    expected: bool,
) -> None:
    assert is_transient_db_error(error) is expected


def test_unclassified_platform_application_error_fallback_is_non_retryable() -> None:
    """Unclassified ApplicationErrors fail fast instead of looping under max_attempts=0."""
    raw = ApplicationError("unexpected internal error", non_retryable=False)

    decision = classify_execute_action_decision(raw, action_name="core.http_request")

    assert decision.classification.owner is RuntimeErrorOwner.PLATFORM
    assert decision.classification.kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
    assert decision.classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert decision.charges_user_retry_budget is False


def test_unclassified_user_error_application_error_remains_retryable_user_budget() -> (
    None
):
    raw = ApplicationError("user failure", type=UserError.__name__, non_retryable=False)

    decision = classify_execute_action_decision(raw, action_name="core.http_request")

    assert decision.classification.owner is RuntimeErrorOwner.USER
    assert decision.classification.retry_disposition is RetryDisposition.RETRYABLE
    assert decision.charges_user_retry_budget is True


def test_mixed_for_each_retryable_batch_charges_user_budget_while_keeping_platform_owner() -> (
    None
):
    """A batch with a retryable user error + retryable platform error must charge user budget."""
    mixed = LoopExecutionError(
        [
            _iteration_error(_lease_contention(), index=0),
            _iteration_error(
                SandboxWorkloadError("timeout", error_code=SandboxErrorCode.TIMEOUT),
                index=1,
            ),
        ]
    )

    decision = classify_execute_action_decision(mixed, action_name="core.http_request")

    assert decision.classification.owner is RuntimeErrorOwner.PLATFORM
    assert decision.classification.retry_disposition is RetryDisposition.RETRYABLE
    assert decision.charges_user_retry_budget is True


def test_pure_platform_retryable_for_each_does_not_charge_user_budget() -> None:
    pure_platform = LoopExecutionError(
        [
            _iteration_error(_lease_contention(), index=0),
            _iteration_error(ActionGatewayUnavailableError(), index=1),
        ]
    )

    decision = classify_execute_action_decision(
        pure_platform, action_name="core.http_request"
    )

    assert decision.classification.owner is RuntimeErrorOwner.PLATFORM
    assert decision.classification.retry_disposition is RetryDisposition.RETRYABLE
    assert decision.charges_user_retry_budget is False


@pytest.mark.parametrize(
    ("error", "expected_retryable"),
    [
        pytest.param(
            OperationalError(
                "SELECT 1", {}, asyncpg.ConnectionFailureError("lost conn")
            ),
            True,
            id="transient-db",
        ),
        pytest.param(
            EndpointConnectionError(endpoint_url="https://sts.example.com"),
            True,
            id="boto-connection",
        ),
        pytest.param(
            httpx.ConnectTimeout("timeout"),
            True,
            id="httpx-timeout",
        ),
        pytest.param(
            SecretResolutionError(
                SecretResolutionErrorCode.THROTTLED,
                alias="s",
                environment="default",
                provider_label="AWS",
            ),
            True,
            id="secret-throttled",
        ),
        pytest.param(
            SecretResolutionError(
                SecretResolutionErrorCode.UNAVAILABLE,
                alias="s",
                environment="default",
                provider_label="Azure Key Vault",
                vendor_code="http_503",
            ),
            True,
            id="secret-unavailable-503",
        ),
        pytest.param(
            SecretResolutionError(
                SecretResolutionErrorCode.UNAVAILABLE,
                alias="s",
                environment="default",
                provider_label="Bitwarden",
                vendor_code="server_not_public",
            ),
            False,
            id="secret-server-not-public",
        ),
        pytest.param(
            SecretResolutionError(
                SecretResolutionErrorCode.UNAVAILABLE,
                alias="s",
                environment="default",
                provider_label="Azure Key Vault",
                vendor_code="dns_failed",
            ),
            False,
            id="secret-dns-failed",
        ),
        pytest.param(
            SecretResolutionError(
                SecretResolutionErrorCode.AUTH_FAILED,
                alias="s",
                environment="default",
                provider_label="Azure Key Vault",
            ),
            False,
            id="secret-auth-failed",
        ),
        pytest.param(
            TunnelRouteError("tunnel missing"),
            False,
            id="tunnel-route-config",
        ),
        pytest.param(
            ValueError("bad config"),
            False,
            id="plain-value-error",
        ),
    ],
)
def test_classify_prepare_shared_context_error_allowlist(
    error: Exception,
    expected_retryable: bool,
) -> None:
    classification = classify_prepare_shared_context_error(error)
    if expected_retryable:
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
    else:
        assert classification is None


def test_result_persistence_error_stays_non_retryable_on_execute_action() -> None:
    """Preserves tc#4623 handoff so execute_action never re-runs user code on S3 persist fail."""
    classification = result_persistence_error_classification(
        EndpointConnectionError(endpoint_url="https://s3.example.com")
    )
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        classification.kind
        is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
    )
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.parametrize(
    ("error", "expected_retry"),
    [
        pytest.param(
            RuntimeError("Executor backend not initialized"),
            RetryDisposition.NON_RETRYABLE,
            id="uninitialized-runtime-error",
        ),
        pytest.param(
            ValueError("Unknown executor backend"),
            RetryDisposition.NON_RETRYABLE,
            id="unknown-backend-config",
        ),
        pytest.param(
            ConnectionError("transient backend socket failure"),
            RetryDisposition.RETRYABLE,
            id="transient-connection-error",
        ),
        pytest.param(
            TimeoutError("backend init timed out"),
            RetryDisposition.RETRYABLE,
            id="transient-timeout-error",
        ),
    ],
)
def test_backend_initialization_error_splits_deterministic_from_transient(
    error: Exception,
    expected_retry: RetryDisposition,
) -> None:
    classification = executor_backend_initialization_error_classification(error)
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        classification.kind is RuntimeErrorKind.EXECUTOR_BACKEND_INITIALIZATION_FAILED
    )
    assert classification.retry_disposition is expected_retry


def test_unclassified_platform_application_error_is_gated_by_flag() -> None:
    """Legacy capped retries preserve incoming non_retryable; X1 forces fail-fast."""
    error = ApplicationError("Unclassified platform failure", type="CustomError")

    legacy_decision = classify_execute_action_decision(
        error,
        action_name="core.http_request",
        allow_unclassified_platform_retry=True,
    )
    assert legacy_decision.classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        legacy_decision.classification.retry_disposition is RetryDisposition.RETRYABLE
    )
    assert legacy_decision.charges_user_retry_budget is False

    x1_decision = classify_execute_action_decision(
        error,
        action_name="core.http_request",
        allow_unclassified_platform_retry=False,
    )
    assert x1_decision.classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        x1_decision.classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    )
    assert x1_decision.charges_user_retry_budget is False


def test_mask_traversal_limit_error_is_non_retryable_user_resource_limit() -> None:
    from tracecat.secrets.common import MaskTraversalLimitError

    decision = classify_execute_action_decision(
        MaskTraversalLimitError("mask node budget exceeded"),
        action_name="core.http_request",
    )
    assert decision.classification.owner is RuntimeErrorOwner.USER
    assert (
        decision.classification.kind is RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED
    )
    assert decision.classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert decision.charges_user_retry_budget is False


@pytest.mark.parametrize(
    ("vendor_code", "attempt", "expected_retryable"),
    [
        pytest.param("fatal", 1, False, id="bitwarden-fatal-fail-fast"),
        pytest.param("exit_1", 1, False, id="bitwarden-exit-1-fail-fast"),
        pytest.param("exit_-6", 1, False, id="bitwarden-exit-sigabrt-fail-fast"),
        pytest.param("connection", 1, True, id="connection-attempt-1-retries"),
        pytest.param("connection", 4, True, id="connection-attempt-4-retries"),
        pytest.param("connection", 5, False, id="connection-attempt-5-stops"),
        pytest.param(
            "spawn_transient", 4, True, id="spawn-transient-attempt-4-retries"
        ),
        pytest.param("spawn_transient", 5, False, id="spawn-transient-attempt-5-stops"),
        pytest.param("http_5xx", 10, True, id="http-5xx-uncapped"),
    ],
)
def test_action_prepare_secret_resolution_bounds_child_and_connection_errors(
    vendor_code: str,
    attempt: int,
    expected_retryable: bool,
) -> None:
    error = SecretResolutionError(
        SecretResolutionErrorCode.UNAVAILABLE,
        alias="s",
        environment="default",
        provider_label="Bitwarden Secrets Manager",
        vendor_code=vendor_code,
    )
    classification = classify_prepare_shared_context_error(error, attempt=attempt)
    if expected_retryable:
        assert classification is not None
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
    else:
        assert classification is None


def test_prepare_certificate_verification_errors_are_not_retryable() -> None:
    import ssl

    from botocore.exceptions import SSLError as BotoSSLError

    cert_err = ssl.SSLCertVerificationError(1, "certificate verify failed")
    boto_ssl_err = BotoSSLError(
        endpoint_url="https://sts.us-east-1.amazonaws.com", error=cert_err
    )
    httpx_err = httpx.ConnectError("tls verify failed")
    httpx_err.__cause__ = cert_err

    assert classify_prepare_shared_context_error(boto_ssl_err) is None
    assert classify_prepare_shared_context_error(httpx_err) is None
    assert classify_prepare_shared_context_error(cert_err) is None

    # Transient EOF/connection reset remains retryable.
    assert (
        classify_prepare_shared_context_error(
            BotoSSLError(
                endpoint_url="https://sts.us-east-1.amazonaws.com",
                error=ssl.SSLEOFError("unexpected eof"),
            )
        )
        is not None
    )
