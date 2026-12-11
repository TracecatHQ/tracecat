import re
from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import HTTPException, Request, Response, status
from fastapi.exception_handlers import http_exception_handler as default_http_handler
from fastapi.responses import ORJSONResponse
from fastapi.routing import APIRoute
from pydantic_core import to_jsonable_python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import (
    AddSearchAttributesRequest,
    ListSearchAttributesRequest,
    RemoveSearchAttributesRequest,
)
from temporalio.service import RPCError, RPCStatusCode
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from tracecat.auth.types import Role
from tracecat.config import TEMPORAL__CLUSTER_NAMESPACE
from tracecat.contexts import ctx_role
from tracecat.db.errors import is_connection_lost, is_data_error
from tracecat.db.exceptions import AuthPoolExhaustedError
from tracecat.dsl.client import get_temporal_client
from tracecat.exceptions import TracecatException
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger
from tracecat.logger.redaction import redact_query_string, redact_url_secrets
from tracecat.middleware.request import build_request_log_context
from tracecat.observability.sentry import (
    capture_api_exception,
    capture_auth_pool_exhaustion,
)
from tracecat.observability.types import AlertPriority
from tracecat.query.errors import (
    TracecatQueryOverflowError,
    TracecatQueryTimeoutError,
)
from tracecat.tables.exceptions import TableRowError
from tracecat.workflow.executions.enums import TemporalSearchAttr

# All Tracecat search attributes are Keyword-typed.
_SEARCH_ATTRIBUTE_TYPES: dict[str, IndexedValueType.ValueType] = {
    attr.value: IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD
    for attr in TemporalSearchAttr
}

TEMPORAL_UNAVAILABLE_RETRY_AFTER_SECONDS = 5
"""`Retry-After` seconds sent with a 503 when Temporal can't take a call."""

DB_CONNECTION_LOST_ERROR_CODE = "db_connection_lost"
"""503 code for a dropped database connection. The registry SDK retries a GET
once on it; the request may have run, so writes are never retried."""
DB_CONNECTION_LOST_RETRY_AFTER_SECONDS = 1
DB_CONNECTION_LOST_MESSAGE = "The database connection was lost. Please retry."

_TRANSIENT_TEMPORAL_RPC_STATUSES = frozenset(
    {
        RPCStatusCode.DEADLINE_EXCEEDED,
        RPCStatusCode.RESOURCE_EXHAUSTED,
        RPCStatusCode.UNAVAILABLE,
    }
)


def without_inputs(errors: Sequence[Any]) -> list[Any]:
    """Request validation errors without the rejected input.

    The input can be large or sensitive, such as an inline image, so it is
    never logged.
    """
    return [
        {key: value for key, value in error.items() if key != "input"}
        if isinstance(error, Mapping)
        else error
        for error in errors
    ]


_SURROGATES = re.compile(r"[\ud800-\udfff]")


def serialize_validation_errors(errors: Sequence[Any]) -> list[Any]:
    """Make validation errors safe for UTF-8 JSON."""
    errors = _replace_surrogates(errors)
    return _replace_surrogates(to_jsonable_python(errors, fallback=str))


def _replace_surrogates(value: Any) -> Any:
    # pydantic_core rejects surrogate keys; fallback=str can reintroduce them.
    if isinstance(value, str):
        return value if value.isascii() else _SURROGATES.sub("\ufffd", value)
    if isinstance(value, (list, tuple)):
        return [_replace_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {
            (
                _replace_surrogates(key) if isinstance(key, str) else key
            ): _replace_surrogates(item)
            for key, item in value.items()
        }
    return value


async def database_exception_handler(request: Request, exc: Exception) -> Response:
    # Handled here, not in the catch-all, so rejected client data and dropped
    # connections do not page.
    if is_connection_lost(exc):
        return _db_connection_lost_response(request, exc)
    if not is_data_error(exc):
        raise exc
    logger.warning(
        "Database rejected request data",
        error_type=type(exc).__name__,
        path=redact_url_secrets(request.url.path),
    )
    return ORJSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": "Request contains a value that cannot be stored"},
    )


def report_db_connection_lost(request: Request, exc: Exception) -> None:
    """Log a dropped database connection and capture it at low priority."""
    capture_api_exception(exc, priority=AlertPriority.LOW, level="warning")
    # Log the route template: webhook paths carry a credential.
    route = request.scope.get("route")
    logger.warning(
        "Database connection lost",
        error_type=type(exc).__name__,
        route=route.path if isinstance(route, APIRoute) else "unmatched",
        method=request.method,
        role=ctx_role.get(),
    )


def _db_connection_lost_response(request: Request, exc: Exception) -> Response:
    """Return a retryable 503 for a dropped database connection."""
    report_db_connection_lost(request, exc)
    return ORJSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": {
                "code": DB_CONNECTION_LOST_ERROR_CODE,
                "message": DB_CONNECTION_LOST_MESSAGE,
            }
        },
        headers={"Retry-After": str(DB_CONNECTION_LOST_RETRY_AFTER_SECONDS)},
    )


async def generic_exception_handler(request: Request, exc: Exception) -> Response:
    logger.exception(
        "Unexpected error",
        exc=exc,
        role=ctx_role.get(),
        params=redact_query_string(str(request.query_params)),
        path=redact_url_secrets(request.url.path),
    )
    return ORJSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"message": "An unexpected error occurred. Please try again later."},
    )


async def http_exception_handler(request: Request, exc: Exception) -> Response:
    """Log HTTP exceptions with tenant context for observability."""
    http_exc = (
        exc if isinstance(exc, StarletteHTTPException) else HTTPException(500, str(exc))
    )
    role = ctx_role.get()
    log_method = logger.warning if http_exc.status_code < 500 else logger.error
    log_method(
        "HTTP error",
        status_code=http_exc.status_code,
        detail=http_exc.detail,
        path=redact_url_secrets(request.url.path),
        method=request.method,
        role=role,
        **build_request_log_context(request),
    )
    return await default_http_handler(request, http_exc)


def auth_pool_exhausted_exception_handler(
    request: Request,
    exc: Exception,
) -> Response:
    """Return a machine-readable 503 for caller-controlled retry handling."""
    auth_exc = (
        exc
        if isinstance(exc, AuthPoolExhaustedError)
        else AuthPoolExhaustedError(str(exc))
    )
    if isinstance(exc, AuthPoolExhaustedError):
        capture_auth_pool_exhaustion(exc)
    logger.error(
        "Authentication database pool exhausted",
        exc=auth_exc,
        path=redact_url_secrets(request.url.path),
        method=request.method,
        role=ctx_role.get(),
    )
    return ORJSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": {
                "code": "auth_database_unavailable",
                "message": (
                    "Authentication database capacity is temporarily unavailable. "
                    "Please retry."
                ),
            }
        },
    )


async def temporal_rpc_exception_handler(request: Request, exc: Exception) -> Response:
    """Return a retryable 503 for transient Temporal faults.

    A deadline is a slow call and goes to triage. Unreachable or rate-limited
    Temporal is an outage and stays urgent. Other RPC failures re-raise to the
    generic 500 handler.
    """
    if not (
        isinstance(exc, RPCError) and exc.status in _TRANSIENT_TEMPORAL_RPC_STATUSES
    ):
        raise exc
    if exc.status == RPCStatusCode.DEADLINE_EXCEEDED:
        capture_api_exception(exc, priority=AlertPriority.LOW, level="warning")
    else:
        capture_api_exception(exc, priority=AlertPriority.URGENT, level="error")
    # Log the route template: webhook paths carry a credential.
    route = request.scope.get("route")
    logger.warning(
        "Temporal temporarily unavailable",
        rpc_status=exc.status.name,
        route=route.path if isinstance(route, APIRoute) else "unmatched",
        method=request.method,
        role=ctx_role.get(),
    )
    return ORJSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "detail": {
                "code": "temporal_unavailable",
                "message": (
                    "The workflow service is temporarily unavailable. Please retry."
                ),
            }
        },
        headers={"Retry-After": str(TEMPORAL_UNAVAILABLE_RETRY_AFTER_SECONDS)},
    )


def bootstrap_role(organization_id: OrganizationID | None = None) -> Role:
    """Role to bootstrap Tracecat services.

    Args:
        organization_id: Optional organization ID to scope the bootstrap role to.
            If None, creates a role without org scope (for platform-level operations).

    Returns:
        Role: A service role with platform superuser privileges for the specified organization.
    """
    return Role(
        type="service",
        service_id="tracecat-bootstrap",
        organization_id=organization_id,
        is_platform_superuser=True,
        scopes=frozenset({"*"}),
    )


async def get_default_organization_id(session: AsyncSession) -> OrganizationID:
    """Get the default (first) organization ID.

    This is used by auth modules that need to read platform-level settings
    before user authentication provides an org context.

    Args:
        session: Database session.

    Returns:
        OrganizationID: The ID of the first organization.

    Raises:
        ValueError: If no organizations exist.
    """
    # Import here to avoid circular imports
    from tracecat.db.models import Organization

    result = await session.execute(
        select(Organization).order_by(Organization.created_at).limit(1)
    )
    org = result.scalar_one_or_none()
    if org is None:
        raise ValueError("No organizations exist. Run bootstrap first.")
    return org.id


def tracecat_exception_handler(request: Request, exc: Exception) -> Response:
    """Generic exception handler for Tracecat exceptions.

    We can customize exceptions to expose only what should be user facing.
    """
    tracecat_exc = (
        exc if isinstance(exc, TracecatException) else TracecatException(str(exc))
    )
    msg = str(tracecat_exc)
    # Pass msg as an argument: loguru formats the message with kwargs, so a
    # literal brace in it (e.g. from user input) would raise.
    logger.error(
        "{}",
        msg,
        role=ctx_role.get(),
        params=redact_query_string(str(request.query_params)),
        path=redact_url_secrets(request.url.path),
        detail=tracecat_exc.detail,
    )
    return ORJSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "type": type(exc).__name__,
            "message": msg,
            "detail": tracecat_exc.detail,
        },
    )


async def table_row_exception_handler(request: Request, exc: Exception) -> Response:
    """Report rejected or conflicting row writes as client errors.

    ``write_conflict`` is a 409 like ``duplicate_value``; clients tell them apart
    by ``detail.code``. Neither is captured as an outage.
    """
    if not isinstance(exc, TableRowError):
        raise exc
    status_code = (
        status.HTTP_409_CONFLICT
        if exc.code in ("duplicate_value", "write_conflict")
        else status.HTTP_400_BAD_REQUEST
    )
    return await http_exception_handler(
        request, HTTPException(status_code=status_code, detail=exc.detail)
    )


def _query_exception_response(
    request: Request,
    exc: TracecatQueryTimeoutError | TracecatQueryOverflowError,
    *,
    status_code: int,
) -> Response:
    logger.warning(
        "Query execution rejected",
        status_code=status_code,
        exception_type=type(exc).__name__,
        path=redact_url_secrets(request.url.path),
        role=ctx_role.get(),
        detail=exc.detail,
    )
    return ORJSONResponse(
        status_code=status_code,
        content={
            "type": type(exc).__name__,
            "message": str(exc),
            "detail": exc.detail,
        },
    )


def query_timeout_exception_handler(request: Request, exc: Exception) -> Response:
    """Return the stable 422 contract for timed-out shared queries."""
    query_exc = (
        exc
        if isinstance(exc, TracecatQueryTimeoutError)
        else TracecatQueryTimeoutError(str(exc))
    )
    return _query_exception_response(
        request,
        query_exc,
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
    )


def query_overflow_exception_handler(request: Request, exc: Exception) -> Response:
    """Return the stable 400 contract for shared-query numeric overflow."""
    query_exc = (
        exc
        if isinstance(exc, TracecatQueryOverflowError)
        else TracecatQueryOverflowError(str(exc))
    )
    return _query_exception_response(
        request,
        query_exc,
        status_code=status.HTTP_400_BAD_REQUEST,
    )


def custom_generate_unique_id(route: APIRoute):
    if route.tags:
        return f"{route.tags[0]}-{route.name}"
    return route.name


def route_name_unique_id(route: APIRoute) -> str:
    """Use the route name as the operation ID, ignoring the route's tags."""
    return route.name


def sort_openapi_paths_by_tag(paths: dict[str, Any]) -> dict[str, Any]:
    """Order OpenAPI paths by their first tag, keeping route order within a tag.

    Mintlify creates API reference sidebar groups in the order tags first
    appear in `paths`, so this sorts the groups alphabetically.
    """

    def first_tag(path_item: tuple[str, Any]) -> str:
        tags = [
            operation["tags"][0]
            for operation in path_item[1].values()
            if isinstance(operation, dict) and operation.get("tags")
        ]
        return min(tags, default="")

    return dict(sorted(paths.items(), key=first_tag))


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=5, min=5, max=20),
    retry=retry_if_exception_type(Exception),
    reraise=True,
)
async def add_temporal_search_attributes():
    """Add search attributes to the Temporal cluster.

    This is an idempotent operation and is safe to run multiple times.
    """
    client = await get_temporal_client()
    namespace = TEMPORAL__CLUSTER_NAMESPACE
    attrs = _SEARCH_ATTRIBUTE_TYPES
    try:
        registered = await client.operator_service.list_search_attributes(
            ListSearchAttributesRequest(namespace=namespace)
        )
        missing_attrs: dict[str, IndexedValueType.ValueType] = {}
        for name, expected_type in attrs.items():
            registered_type = registered.custom_attributes.get(name)
            if registered_type is None:
                missing_attrs[name] = expected_type
            elif registered_type != expected_type:
                raise RuntimeError(
                    "Temporal search attribute has an unexpected type: "
                    f"{name} (expected {expected_type}, got {registered_type})"
                )

        if not missing_attrs:
            logger.info(
                "Temporal search attributes already registered",
                namespace=namespace,
                search_attributes=list(_SEARCH_ATTRIBUTE_TYPES),
            )
            return

        await client.operator_service.add_search_attributes(
            AddSearchAttributesRequest(
                search_attributes=missing_attrs,
                namespace=namespace,
            )
        )
    except Exception as e:
        if isinstance(e, RPCError) and e.status == RPCStatusCode.PERMISSION_DENIED:
            # Cloud runtime credentials may lack operator-service access.
            # Attributes must be provisioned externally in these deployments.
            logger.warning(
                "Skipping automatic Temporal search attribute registration: "
                "operator access denied; provision search attributes externally",
                namespace=namespace,
                exc=e,
            )
            return
        logger.error(
            "Error adding temporal search attributes",
            exc=e,
            namespace=namespace,
        )
        raise
    logger.info(
        "Temporal search attributes added",
        namespace=namespace,
        search_attributes=list(missing_attrs.keys()),
    )


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=5, min=5, max=20),
    retry=retry_if_exception_type(Exception),
    reraise=True,
)
async def remove_temporal_search_attributes():
    """Remove search attributes from the Temporal cluster.

    This is an idempotent operation and is safe to run multiple times.
    """
    client = await get_temporal_client()
    namespace = TEMPORAL__CLUSTER_NAMESPACE
    try:
        await client.operator_service.remove_search_attributes(
            RemoveSearchAttributesRequest(
                search_attributes=list(_SEARCH_ATTRIBUTE_TYPES),
                namespace=namespace,
            )
        )
    except Exception as e:
        logger.error(
            "Error removing temporal search attributes",
            exc=e,
            namespace=namespace,
            search_attributes=list(_SEARCH_ATTRIBUTE_TYPES),
        )
    else:
        logger.info(
            "Temporal search attributes removed",
            namespace=namespace,
            search_attributes=list(_SEARCH_ATTRIBUTE_TYPES),
        )
