"""Action gateway FastAPI application."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Request,
    Response,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import ORJSONResponse
from sqlalchemy.exc import DBAPIError

from tracecat.api.common import (
    database_exception_handler,
    query_overflow_exception_handler,
    query_timeout_exception_handler,
    serialize_validation_errors,
    table_row_exception_handler,
    without_inputs,
)
from tracecat.auth.credentials import get_bearer_token
from tracecat.contexts import ctx_role
from tracecat.db.errors import CONNECTION_LOST_ERRORS
from tracecat.executor.action_gateway.db_gate import (
    GatewayAdmissionRefusedError,
    admission_refused_exception_handler,
    hold_org_db_session_unit,
)
from tracecat.executor.action_gateway.error_tracker import (
    ACTION_GATEWAY_ERROR_OWNER_HEADER,
    ACTION_GATEWAY_PLATFORM_ERROR_OWNER,
    GATEWAY_ADMISSION_REFUSED_SCOPE_KEY,
    record_platform_gateway_error,
)
from tracecat.executor.action_gateway.policy import (
    enforce_agent_script_gateway_access,
)
from tracecat.logger import logger
from tracecat.observability.otel import instrument_fastapi_app
from tracecat.query.errors import (
    TracecatQueryOverflowError,
    TracecatQueryTimeoutError,
)
from tracecat.tables.exceptions import TableRowError

router = APIRouter(
    prefix="/internal",
    tags=["action-gateway"],
    include_in_schema=False,
)


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def _mark_platform_gateway_response(request: Request, response: Response) -> Response:
    """Tag Action Gateway 5xx responses as platform-owned and record host attestation."""
    if response.status_code >= 500 and not request.scope.get(
        GATEWAY_ADMISSION_REFUSED_SCOPE_KEY
    ):
        response.headers[ACTION_GATEWAY_ERROR_OWNER_HEADER] = (
            ACTION_GATEWAY_PLATFORM_ERROR_OWNER
        )
        if token := get_bearer_token(request):
            record_platform_gateway_error(token)
    return response


async def request_logging_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Log action gateway requests without query strings."""
    started_at = time.perf_counter()
    response: Response | None = None
    try:
        response = _mark_platform_gateway_response(request, await call_next(request))
        return response
    finally:
        status_code = response.status_code if response is not None else 500
        logger.info(
            "Action Gateway request",
            method=request.method,
            path=request.url.path,
            status_code=status_code,
            elapsed_ms=round((time.perf_counter() - started_at) * 1000, 2),
        )


def validation_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle validation errors for action gateway-served internal routes.

    The rejected input is left out: the executor turns this response into an
    action error that is kept with the run.
    """
    errors = (
        serialize_validation_errors(without_inputs(exc.errors()))
        if isinstance(exc, RequestValidationError)
        else str(exc)
    )
    logger.error(
        "Action Gateway validation error",
        method=request.method,
        path=request.url.path,
        errors=errors,
    )
    return ORJSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": errors},
    )


def entitlement_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle entitlement errors for action gateway-served internal routes."""
    detail = getattr(exc, "detail", None)
    logger.warning(
        "Action Gateway entitlement required",
        path=request.url.path,
        detail=detail,
    )
    return ORJSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "type": "EntitlementRequired",
            "message": str(exc),
            "detail": detail,
        },
    )


def scope_denied_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle scope errors for action gateway-served internal routes."""
    required_scopes = getattr(exc, "required_scopes", ())
    missing_scopes = getattr(exc, "missing_scopes", ())
    logger.warning(
        "Action Gateway scope denied",
        required_scopes=required_scopes,
        missing_scopes=missing_scopes,
        path=request.url.path,
        role=ctx_role.get(),
    )
    return ORJSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "error": {
                "code": "insufficient_scope",
                "message": str(exc),
                "required_scopes": required_scopes,
                "missing_scopes": missing_scopes,
            }
        },
    )


def _include_internal_routers(app: FastAPI) -> None:
    """Mount the API's executor-facing internal routers onto the action gateway."""
    from tracecat_ee.cases.views.internal_router import (
        router as internal_case_views_router,
    )

    from tracecat.agent.preset.internal_router import (
        router as internal_agent_preset_router,
    )
    from tracecat.agent.skill.internal_router import (
        router as internal_agent_skill_router,
    )
    from tracecat.case_types.internal_router import (
        router as internal_case_types_router,
    )
    from tracecat.cases.attachments.internal_router import (
        router as internal_case_attachments_router,
    )
    from tracecat.cases.internal_router import (
        comments_router as internal_comments_router,
    )
    from tracecat.cases.internal_router import router as internal_cases_router
    from tracecat.cases.rows.internal_router import (
        linked_cases_router as internal_case_linked_cases_router,
    )
    from tracecat.cases.rows.internal_router import router as internal_case_rows_router
    from tracecat.cases.tag_definitions.internal_router import (
        router as internal_case_tag_definitions_router,
    )
    from tracecat.cases.tags.internal_router import router as internal_case_tags_router
    from tracecat.deduplicate.internal_router import (
        router as internal_deduplicate_router,
    )
    from tracecat.forms.internal_router import router as internal_forms_router
    from tracecat.notifications.internal_router import (
        router as internal_notifications_router,
    )
    from tracecat.tables.internal_router import router as internal_tables_router
    from tracecat.tags.internal_router import router as internal_workflow_tags_router
    from tracecat.variables.internal_router import router as internal_variables_router
    from tracecat.workflow.executions.internal_router import (
        router as internal_workflows_router,
    )

    app.include_router(internal_agent_preset_router)
    app.include_router(internal_agent_skill_router)
    app.include_router(internal_case_attachments_router)
    app.include_router(internal_cases_router)
    app.include_router(internal_case_types_router)
    app.include_router(internal_deduplicate_router)
    app.include_router(internal_case_rows_router)
    app.include_router(internal_case_linked_cases_router)
    app.include_router(internal_comments_router)
    app.include_router(internal_case_tags_router)
    app.include_router(internal_case_tag_definitions_router)
    app.include_router(internal_case_views_router)
    app.include_router(internal_forms_router)
    app.include_router(internal_notifications_router)
    app.include_router(internal_tables_router)
    app.include_router(internal_workflow_tags_router)
    app.include_router(internal_variables_router)
    app.include_router(internal_workflows_router)


def _add_exception_handlers(app: FastAPI) -> None:
    """Install API-compatible exception handlers on the action gateway."""
    from fastapi import HTTPException
    from temporalio.service import RPCError

    from tracecat.api.common import (
        auth_pool_exhausted_exception_handler,
        generic_exception_handler,
        http_exception_handler,
        temporal_rpc_exception_handler,
        tracecat_exception_handler,
    )
    from tracecat.db.exceptions import AuthPoolExhaustedError
    from tracecat.exceptions import (
        EntitlementRequired,
        ScopeDeniedError,
        TracecatException,
    )
    from tracecat.forms.exceptions import FormError, form_error_handler

    async def action_gateway_generic_exception_handler(
        request: Request, exc: Exception
    ) -> Response:
        response = await generic_exception_handler(request, exc)
        return _mark_platform_gateway_response(request, response)

    app.add_exception_handler(Exception, action_gateway_generic_exception_handler)
    app.add_exception_handler(
        AuthPoolExhaustedError,
        auth_pool_exhausted_exception_handler,
    )
    app.add_exception_handler(
        GatewayAdmissionRefusedError,
        admission_refused_exception_handler,
    )
    for db_exc_type in (DBAPIError, *CONNECTION_LOST_ERRORS):
        app.add_exception_handler(db_exc_type, database_exception_handler)
    app.add_exception_handler(TracecatException, tracecat_exception_handler)
    app.add_exception_handler(TableRowError, table_row_exception_handler)
    app.add_exception_handler(FormError, form_error_handler)
    app.add_exception_handler(RPCError, temporal_rpc_exception_handler)
    app.add_exception_handler(
        TracecatQueryTimeoutError,
        query_timeout_exception_handler,
    )
    app.add_exception_handler(
        TracecatQueryOverflowError,
        query_overflow_exception_handler,
    )
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(EntitlementRequired, entitlement_exception_handler)
    app.add_exception_handler(ScopeDeniedError, scope_denied_exception_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)


def create_app(**kwargs) -> FastAPI:
    """Create the executor-local action gateway app."""
    dependencies = [
        *kwargs.pop("dependencies", ()),
        Depends(enforce_agent_script_gateway_access),
        # After the policy, so a denied call never takes a unit.
        Depends(hold_org_db_session_unit),
    ]
    app = FastAPI(
        title="Tracecat Action Gateway",
        version="0",
        default_response_class=ORJSONResponse,
        dependencies=dependencies,
        **kwargs,
    )

    app.middleware("http")(request_logging_middleware)
    app.include_router(router)
    _include_internal_routers(app)
    _add_exception_handlers(app)
    instrument_fastapi_app(app, service_name="tracecat-executor")
    return app
