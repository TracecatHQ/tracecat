"""Focused tests for executor error classification policy."""

from __future__ import annotations

import socket

import aiohttp
import asyncpg
import httpx
import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    ParamValidationError,
    ProfileNotFound,
    UnknownRegionError,
)
from cryptography.fernet import InvalidToken
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import (
    DataError,
    DBAPIError,
    DisconnectionError,
    IntegrityError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.exc import (
    InterfaceError as SQLAlchemyInterfaceError,
)
from sqlalchemy.exc import (
    TimeoutError as SQLAlchemyTimeoutError,
)
from tracecat_ee.secrets.errors import SecretResolutionError
from tracecat_ee.tunnels.routing import TunnelRouteError

from tracecat.db.exceptions import (
    DatabaseCredentialUnavailableError,
    DatabasePoolAcquisitionOrderError,
)
from tracecat.exceptions import (
    EntitlementRequired,
    ExecutionError,
    LoopExecutionError,
    RegistryError,
    TracecatCredentialsError,
    TracecatExpressionError,
)
from tracecat.executor.error_policy import (
    classify_execute_action_error,
    classify_prepare_shared_context_error,
    executor_backend_initialization_error_classification,
)
from tracecat.executor.registry_artifacts import (
    RegistryArtifactCacheLeaseContentionError,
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


def test_backend_initialization_error_is_retryable_platform_error() -> None:
    result = executor_backend_initialization_error_classification(
        RuntimeError("backend unavailable")
    )

    assert result.owner is RuntimeErrorOwner.PLATFORM
    assert result.kind is RuntimeErrorKind.EXECUTOR_BACKEND_INITIALIZATION_FAILED
    assert result.retry_disposition is RetryDisposition.RETRYABLE
    assert result.cause_type == "RuntimeError"


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            OperationalError("SELECT 1", {}, Exception("db down")),
            id="sqlalchemy-operational",
        ),
        pytest.param(
            SQLAlchemyInterfaceError("SELECT 1", {}, Exception("conn closed")),
            id="sqlalchemy-interface",
        ),
        pytest.param(
            DBAPIError(
                "SELECT 1", {}, Exception("conn reset"), connection_invalidated=True
            ),
            id="sqlalchemy-dbapi-invalidated",
        ),
        pytest.param(
            SQLAlchemyTimeoutError("QueuePool limit reached"),
            id="sqlalchemy-pool-timeout",
        ),
        pytest.param(
            DisconnectionError("connection invalidated"),
            id="sqlalchemy-disconnection",
        ),
        pytest.param(
            asyncpg.ConnectionFailureError("connection lost"),
            id="asyncpg-connection-failure",
        ),
        pytest.param(
            asyncpg.CannotConnectNowError("starting up"),
            id="asyncpg-cannot-connect-now",
        ),
        pytest.param(
            asyncpg.TooManyConnectionsError("too many connections"),
            id="asyncpg-too-many-connections",
        ),
        pytest.param(
            asyncpg.InterfaceError("connection is closed"),
            id="asyncpg-interface",
        ),
        pytest.param(ConnectionResetError("connection lost"), id="connection-error"),
        pytest.param(TimeoutError("db pool timed out"), id="timeout"),
        pytest.param(socket.gaierror(-3, "temporary failure"), id="dns-gaierror"),
        pytest.param(
            DatabaseCredentialUnavailableError("sts unreachable"),
            id="db-cred-unavailable",
        ),
        pytest.param(
            EndpointConnectionError(endpoint_url="https://sts.example.com"),
            id="botocore-endpoint",
        ),
        pytest.param(
            httpx.RemoteProtocolError("server disconnected"),
            id="httpx-remote-protocol",
        ),
    ],
)
def test_prepare_shared_context_classifies_platform_io_as_retryable(
    error: Exception,
) -> None:
    result = classify_prepare_shared_context_error(error)

    assert result is not None
    assert result.owner is RuntimeErrorOwner.PLATFORM
    assert result.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
    assert result.retry_disposition is RetryDisposition.RETRYABLE
    assert result.cause_type == type(error).__name__


@pytest.mark.parametrize(
    "code",
    [
        SecretResolutionErrorCode.UNAVAILABLE,
        SecretResolutionErrorCode.THROTTLED,
        SecretResolutionErrorCode.TIMEOUT,
    ],
)
def test_prepare_shared_context_retries_transient_external_secret_errors(
    code: SecretResolutionErrorCode,
) -> None:
    error = SecretResolutionError(
        code,
        alias="svc",
        environment="default",
        provider_label="AWS",
    )

    result = classify_prepare_shared_context_error(error)

    assert result is not None
    assert result.owner is RuntimeErrorOwner.PLATFORM
    assert result.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
    assert result.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.parametrize(
    "code",
    [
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
        SecretResolutionErrorCode.AUTH_FAILED,
        SecretResolutionErrorCode.ASSUME_ROLE_FAILED,
        SecretResolutionErrorCode.UNKNOWN,
    ],
)
def test_prepare_shared_context_leaves_permanent_external_secret_errors_unclassified(
    code: SecretResolutionErrorCode,
) -> None:
    error = SecretResolutionError(
        code,
        alias="svc",
        environment="default",
        provider_label="AWS",
    )

    assert classify_prepare_shared_context_error(error) is None


def test_prepare_shared_context_distinguishes_tunnel_dns_from_config_errors() -> None:
    dns_error = TunnelRouteError("Tunnel gateway host is unreachable")
    dns_error.__cause__ = OSError("temporary failure in name resolution")
    dns_result = classify_prepare_shared_context_error(dns_error)
    assert dns_result is not None
    assert dns_result.owner is RuntimeErrorOwner.PLATFORM
    assert dns_result.kind is RuntimeErrorKind.EXECUTOR_PREPARATION_FAILED
    assert dns_result.retry_disposition is RetryDisposition.RETRYABLE

    config_error = TunnelRouteError("Tunnel 'corp' is disabled")
    assert classify_prepare_shared_context_error(config_error) is None


def test_prepare_shared_context_leaves_user_and_deterministic_errors_unclassified() -> (
    None
):
    class _Sample(BaseModel):
        value: int

    try:
        _Sample.model_validate({"value": "not-an-int"})
    except ValidationError as exc:
        validation_error = exc
    else:
        raise AssertionError("expected ValidationError")

    non_platform_errors: list[Exception] = [
        EntitlementRequired("custom_registry"),
        TracecatCredentialsError("Missing workspace secrets: svc"),
        TracecatExpressionError("bad expression"),
        RegistryError("Action not found in manifest"),
        validation_error,
        InvalidToken(),
        ValueError("duplicate secret key"),
        TypeError("unexpected type"),
        KeyError("missing"),
        DatabasePoolAcquisitionOrderError("wrong pool order"),
        RuntimeError("deterministic prepare bug"),
        AssertionError("unexpected invariant bug"),
        ZeroDivisionError("division by zero"),
        ClientError({"Error": {"Code": "AccessDenied"}}, "AssumeRole"),
        ParamValidationError(report="Invalid length for parameter RoleSessionName"),
        UnknownRegionError(region_name="mars-north-1", error_msg="unknown region"),
        ProfileNotFound(profile="custom"),
        httpx.UnsupportedProtocol("bad scheme"),
        httpx.LocalProtocolError("malformed client request"),
        aiohttp.InvalidURL("not-a-url"),
        IntegrityError("INSERT INTO t", {}, Exception("unique violation")),
        ProgrammingError("SELECT bad_col", {}, Exception("undefined column")),
        DataError("SELECT 1", {}, Exception("invalid input syntax")),
        DBAPIError(
            "SELECT 1", {}, Exception("query bug"), connection_invalidated=False
        ),
        asyncpg.UniqueViolationError("duplicate key"),
        asyncpg.UndefinedTableError("relation does not exist"),
        asyncpg.ClientConfigurationError("invalid client config"),
        PermissionError("permission denied on registry cache"),
        FileNotFoundError("artifact missing from registry cache"),
        OSError("generic local os error"),
    ]
    for error in non_platform_errors:
        assert classify_prepare_shared_context_error(error) is None, type(
            error
        ).__name__
