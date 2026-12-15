from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import orjson
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Request,
    Response,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, ORJSONResponse

# Private FastAPI 0.137 class (pinned in pyproject.toml; fails loudly on upgrade).
# Walk metadata directly instead of calling _iter_routes_with_context(), which
# eagerly materializes Dependant trees and Pydantic TypeAdapters (~77 MiB).
from fastapi.routing import APIRoute, _IncludedRouter
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException
from starlette.routing import BaseRoute, compile_path, get_route_path
from temporalio.service import RPCError
from tracecat_ee.admin.router import router as admin_router
from tracecat_ee.agent.approvals.router import router as approvals_router
from tracecat_ee.agent.session_views.router import (
    router as agent_session_views_router,
)
from tracecat_ee.cases.transfer.router import router as case_transfer_router
from tracecat_ee.cases.views.router import router as case_views_router
from tracecat_ee.scim.protocol import (
    is_scim_path,
    scim_error_response,
    scim_http_exception_handler,
    scim_validation_exception_handler,
)
from tracecat_ee.scim.protocol import router as scim_protocol_router
from tracecat_ee.scim.router import connections_router as scim_connections_router
from tracecat_ee.scim.router import mappings_router as scim_mappings_router
from tracecat_ee.secrets.references.router import router as external_secrets_router
from tracecat_ee.secrets.references.router import (
    stores_router as workspace_secret_stores_router,
)
from tracecat_ee.secrets.stores.router import router as org_secret_stores_router
from tracecat_ee.tunnels.gateways import (
    kubernetes_enabled,
    start_tunnel_gateway_reconciler,
    validate_gateway_config,
)
from tracecat_ee.tunnels.router import gateway_router as tunnel_gateway_router
from tracecat_ee.tunnels.router import router as tunnels_router
from tracecat_ee.tunnels.server_router import router as tunnel_server_router
from tracecat_ee.workflow_run_views.router import router as workflow_run_views_router

from tracecat import config
from tracecat.admin.agent.router import router as admin_agent_router
from tracecat.admin.build_info.router import router as admin_build_router
from tracecat.admin.maintenance.router import router as admin_maintenance_router
from tracecat.admin.registry.router import router as admin_registry_router
from tracecat.admin.slack_app.router import router as admin_slack_app_router
from tracecat.admission.leases import shutdown_lease_store
from tracecat.agent.access.router import router as agent_model_access_router
from tracecat.agent.approvals.policy import ApproverNotAllowedError
from tracecat.agent.approvals.schemas import (
    ApproverNotAllowedErrorBody,
    ApproverNotAllowedResponse,
)
from tracecat.agent.backends.registry import get_agent_backends
from tracecat.agent.catalog.loader import load_platform_catalog_on_startup
from tracecat.agent.catalog.router import router as agent_catalog_router
from tracecat.agent.channels.bots.provider import get_channel_bot_admin
from tracecat.agent.channels.bots.router import (
    public_router as agent_channel_bots_public_router,
)
from tracecat.agent.channels.bots.router import router as agent_channel_bots_router
from tracecat.agent.channels.legacy.management_router import (
    router as agent_channels_management_router,
)
from tracecat.agent.channels.legacy.router import router as agent_channels_router
from tracecat.agent.channels.users.router import (
    link_router as agent_channel_links_router,
)
from tracecat.agent.channels.users.router import router as agent_channel_users_router
from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.agent.federation.internal_router import (
    router as workload_identity_internal_router,
)
from tracecat.agent.federation.issuer import (
    ISSUER_PATH_PREFIX as WORKLOAD_IDENTITY_ISSUER_PREFIX,
)
from tracecat.agent.federation.keys import (
    warm_signing_key_on_startup as warm_workload_identity_signing_key,
)
from tracecat.agent.federation.router import router as workload_identity_router
from tracecat.agent.federation.schemas import FederatedErrorDetail
from tracecat.agent.folders.router import router as agent_folders_router
from tracecat.agent.peers.router import router as agent_peer_groups_router
from tracecat.agent.preset.router import router as agent_preset_router
from tracecat.agent.provider.router import router as agent_custom_provider_router
from tracecat.agent.provider_key.router import router as agent_provider_key_router
from tracecat.agent.router import router as agent_router
from tracecat.agent.router import workspace_router as agent_workspace_router
from tracecat.agent.session.router import router as agent_session_router
from tracecat.agent.session.views_router import (
    router as agent_session_builtin_views_router,
)
from tracecat.agent.skill.folders.router import router as skill_folders_router
from tracecat.agent.skill.router import router as agent_skill_router
from tracecat.agent.skill.tags.definitions_router import (
    router as skill_tag_definitions_router,
)
from tracecat.agent.skill.tags.router import router as skill_tags_router
from tracecat.agent.tags.definitions_router import (
    router as agent_tag_definitions_router,
)
from tracecat.agent.tags.router import router as agent_preset_tags_router
from tracecat.agent.usage.router import router as agent_usage_router
from tracecat.agent.usage.router import (
    workspace_router as agent_usage_workspace_router,
)
from tracecat.api.common import (
    DB_CONNECTION_LOST_MESSAGE,
    DB_CONNECTION_LOST_RETRY_AFTER_SECONDS,
    add_temporal_search_attributes,
    auth_pool_exhausted_exception_handler,
    bootstrap_role,
    custom_generate_unique_id,
    database_exception_handler,
    generic_exception_handler,
    http_exception_handler,
    query_overflow_exception_handler,
    query_timeout_exception_handler,
    report_db_connection_lost,
    serialize_validation_errors,
    sort_openapi_paths_by_tag,
    table_row_exception_handler,
    temporal_rpc_exception_handler,
    tracecat_exception_handler,
    without_inputs,
)
from tracecat.api.extensions import (
    include_api_extension_routers,
    spawn_api_extension_tasks,
)
from tracecat.api.lifespan import LifespanTaskSupervisor
from tracecat.auth.credentials import (
    authenticated_user_only,
    require_superuser,
    require_superuser_step_up,
)
from tracecat.auth.dependencies import (
    UserOrServiceAccountRole,
    require_any_auth_type_enabled,
    require_workspace_id_path,
)
from tracecat.auth.discovery import router as auth_discovery_router
from tracecat.auth.enums import AuthType
from tracecat.auth.mfa.router import router as mfa_router
from tracecat.auth.oidc import create_platform_oauth_client, oidc_auth_type_enabled
from tracecat.auth.router import router as users_router
from tracecat.auth.saml import router as saml_router
from tracecat.auth.schemas import UserCreate, UserRead, UserUpdate
from tracecat.auth.secrets import get_user_auth_secret
from tracecat.auth.types import Role
from tracecat.auth.users import (
    FastAPIUsersException,
    InvalidEmailException,
    auth_backend,
    fastapi_users,
)
from tracecat.authz.rbac.router import roles_router as rbac_roles_read_router
from tracecat.authz.rbac.router import (
    user_assignments_router as rbac_user_assignments_router,
)
from tracecat.authz.rbac.router import user_scopes_router
from tracecat.authz.seeding import seed_all_system_data
from tracecat.branding.router import public_router as public_branding_router
from tracecat.branding.router import router as branding_router
from tracecat.build_info import AppVersionRead, get_app_version_info
from tracecat.cases.attachments.router import router as case_attachments_router
from tracecat.cases.dropdowns.router import definitions_router as case_dropdowns_router
from tracecat.cases.dropdowns.router import values_router as case_dropdown_values_router
from tracecat.cases.durations.legacy_sync_keys import delete_legacy_sync_keys
from tracecat.cases.durations.router import router as case_durations_router
from tracecat.cases.router import CASE_SEARCH_PATH_SUFFIXES
from tracecat.cases.router import case_fields_router as case_fields_router
from tracecat.cases.router import cases_router as cases_router
from tracecat.cases.rows.router import linked_cases_router as case_linked_cases_router
from tracecat.cases.rows.router import router as case_rows_router
from tracecat.cases.tag_definitions.router import (
    router as case_tag_definitions_router,
)
from tracecat.cases.tags.router import router as case_tags_router
from tracecat.cases.versions.router import router as case_versions_router
from tracecat.change_sets.router import router as overrides_router
from tracecat.content_pack.router import router as content_pack_router
from tracecat.contexts import ctx_role
from tracecat.db.dependencies import AsyncDBSessionBypass
from tracecat.db.engine import (
    get_async_session_bypass_rls_context_manager,
    verify_rls_enforceable_login,
)
from tracecat.db.errors import (
    CONNECTION_LOST_ERRORS,
    is_connection_lost,
    is_data_error,
)
from tracecat.db.exceptions import AuthPoolExhaustedError
from tracecat.db.rls import set_rls_context_from_role
from tracecat.db.soft_delete import assert_soft_delete_listener_registered
from tracecat.editor.router import router as editor_router
from tracecat.email.transport import SMTPTransport
from tracecat.exceptions import (
    EntitlementRequired,
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatException,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.feature_flags import FeatureFlag, FlagLike, is_feature_enabled
from tracecat.feature_flags.router import router as feature_flags_router
from tracecat.forms.exceptions import FormError, form_error_handler
from tracecat.forms.router import intake_router as forms_intake_router
from tracecat.forms.router import router as forms_router
from tracecat.forms.storage import run_file_expiry
from tracecat.integrations.router import (
    integrations_router,
    mcp_router,
    providers_router,
)
from tracecat.integrations.router import (
    oauth_router as integrations_oauth_router,
)
from tracecat.invitations.consumer import start_invitation_email_consumer
from tracecat.invitations.router import router as invitations_router
from tracecat.logger import logger
from tracecat.logger.redaction import (
    install_uvicorn_url_secret_redaction,
    redact_query_string,
    redact_url_secrets,
)
from tracecat.managed_resources.guard import (
    LOCKED_MESSAGE,
    ManagedResourceLockedError,
)
from tracecat.managed_resources.router import router as managed_resources_router
from tracecat.mcp.access.router import router as mcp_access_router
from tracecat.mcp.oidc import router as mcp_oidc_router
from tracecat.mcp.personal_access_tokens.router import (
    router as mcp_personal_access_tokens_router,
)
from tracecat.middleware import (
    RequestLoggingMiddleware,
)
from tracecat.middleware.disconnect import CancelOnDisconnectMiddleware
from tracecat.middleware.request import build_request_log_context
from tracecat.middleware.security import SecurityHeadersMiddleware
from tracecat.middleware.url_secret_errors import URLSecretErrorMiddleware
from tracecat.notifications.router import (
    preferences_router as notification_preferences_router,
)
from tracecat.notifications.router import router as notifications_router
from tracecat.notifications.router import send_router as notification_send_router
from tracecat.notifications.subscriptions.router import (
    router as notification_subscriptions_router,
)
from tracecat.observability.otel import (
    TRACE_ID_HEADER,
    TRACE_SAMPLED_HEADER,
    instrument_fastapi_app,
    shutdown_platform_tracing,
)
from tracecat.observability.sentry import initialize_api_sentry_from_environment
from tracecat.organization.management import (
    ensure_default_organization,
    get_default_organization_id,
)
from tracecat.organization.router import router as org_router
from tracecat.query.errors import (
    TracecatQueryOverflowError,
    TracecatQueryTimeoutError,
)
from tracecat.registry.actions.router import router as registry_actions_router
from tracecat.registry.repositories.router import router as registry_repos_router
from tracecat.registry.sync.jobs import sync_platform_registry_on_startup
from tracecat.response_actions.router import defend_router
from tracecat.response_actions.router import router as response_actions_router
from tracecat.search.embeddings.router import router as embedding_configuration_router
from tracecat.secrets.router import org_router as org_secrets_router
from tracecat.secrets.router import router as secrets_router
from tracecat.service_accounts.router import (
    org_router as org_service_accounts_router,
)
from tracecat.service_accounts.router import (
    workspace_router as workspace_service_accounts_router,
)
from tracecat.settings.router import router as org_settings_router
from tracecat.settings.service import SettingsService, get_setting_override
from tracecat.storage.blob import (
    close_storage_client_cache,
    configure_bucket_lifecycle,
    ensure_bucket_exists,
)
from tracecat.tables.exceptions import TableRowError
from tracecat.tables.folders.router import router as table_folders_router
from tracecat.tables.router import router as tables_router
from tracecat.tags.router import router as tags_router
from tracecat.triggers.exceptions import TriggerError, trigger_error_handler
from tracecat.triggers.ingest.aws_sns.router import router as trigger_ingest_router
from tracecat.triggers.router import event_sources_router, triggers_router
from tracecat.triggers.runs.router import router as trigger_runs_router
from tracecat.variables.router import router as variables_router
from tracecat.vcs.router import org_router as vcs_router
from tracecat.webhooks.router import router as webhook_router
from tracecat.workflow.actions.router import router as workflow_actions_router
from tracecat.workflow.events.router import router as workflow_events_router
from tracecat.workflow.executions.router import (
    router as workflow_executions_router,
)
from tracecat.workflow.executions.router import (
    workflow_router as workflow_executions_workflow_router,
)
from tracecat.workflow.graph.router import router as workflow_graph_router
from tracecat.workflow.management.folders.router import (
    router as workflow_folders_router,
)
from tracecat.workflow.management.router import router as workflow_management_router
from tracecat.workflow.schedules.router import router as schedules_router
from tracecat.workflow.store.router import router as workflow_store_router
from tracecat.workflow.tags.router import router as workflow_tags_router
from tracecat.workspace_sync.operations.router import router as sync_operations_router
from tracecat.workspaces.router import router as workspaces_router
from tracecat.workspaces.service import WorkspaceService


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_agent_backends()  # Fail startup on invalid or duplicate installed plugins.
    # USER_AUTH_SECRET is required for all auth types — UserManager uses it
    # for password reset and email verification token signing. Validated here
    # (not in create_app) because the app module is imported at collection time
    # by tests and OpenAPI generation, before secrets are available.
    get_user_auth_secret()
    assert_soft_delete_listener_registered()
    validate_gateway_config()
    await verify_rls_enforceable_login()

    # Storage
    await ensure_bucket_exists(config.TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS)
    await ensure_bucket_exists(config.TRACECAT__BLOB_STORAGE_BUCKET_REGISTRY)
    await ensure_bucket_exists(config.TRACECAT__BLOB_STORAGE_BUCKET_SKILLS)
    if is_feature_enabled(FeatureFlag.AGENT_FS_PERSISTENCE):
        await ensure_bucket_exists(config.TRACECAT__BLOB_STORAGE_BUCKET_AGENT)

    # Workflow bucket with lifecycle expiration
    await ensure_bucket_exists(config.TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW)
    if config.TRACECAT__WORKFLOW_ARTIFACT_RETENTION_DAYS > 0:
        await configure_bucket_lifecycle(
            bucket=config.TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW,
            expiration_days=config.TRACECAT__WORKFLOW_ARTIFACT_RETENTION_DAYS,
        )

    await ensure_default_organization()

    async with get_async_session_bypass_rls_context_manager() as session:
        await setup_rbac_defaults(session)
    await warm_workload_identity_signing_key()

    # All in-process background tasks run under a lifespan-owned supervisor.
    # On SIGTERM, uvicorn drains ASGI requests but not these tasks; the
    # supervisor keeps strong references to them and drains them in a bounded
    # period so they are not silently dropped or garbage collected at
    # shutdown. Critical work must still checkpoint to durable storage.
    supervisor = LifespanTaskSupervisor(
        drain_timeout=config.TRACECAT__API_TASK_DRAIN_TIMEOUT
    )

    # Temporal Cloud runtime credentials may not have operator-service access
    # to inspect or register namespace search attributes. Keep registration
    # supervised and visible without making that administrative permission a
    # prerequisite for API availability.
    supervisor.spawn(
        add_temporal_search_attributes(),
        name="temporal_search_attribute_registration",
        kind="finite",
    )

    # Spawn platform registry sync as background task (non-blocking)
    # Uses leader election to prevent race conditions across multiple API processes
    supervisor.spawn(
        sync_platform_registry_on_startup(),
        name="platform_registry_sync",
        kind="finite",
    )
    supervisor.spawn(
        load_platform_catalog_on_startup(),
        name="platform_catalog_load",
        kind="finite",
    )

    supervisor.spawn(
        delete_legacy_sync_keys(),
        name="case_duration_sync_key_cleanup",
        kind="finite",
    )
    supervisor.spawn_stoppable(run_file_expiry, name="form_file_expiry")

    if kubernetes_enabled():
        supervisor.spawn_stoppable(
            start_tunnel_gateway_reconciler,
            name="tunnel_gateway_reconciler",
        )

    # SMTP configuration is loaded at process startup; enabling it needs a restart.
    if SMTPTransport.from_config() is not None:
        supervisor.spawn_stoppable(
            start_invitation_email_consumer,
            name="invitation_email_consumer",
        )

    spawn_api_extension_tasks(supervisor)

    logger.info(
        "Feature flags", feature_flags=[f.value for f in config.TRACECAT__FEATURE_FLAGS]
    )
    logger.info("RLS mode", rls_mode=config.TRACECAT__RLS_MODE.value)
    logger.info("API startup complete")

    yield

    await supervisor.drain()
    await close_storage_client_cache()
    await shutdown_lease_store()
    shutdown_platform_tracing()


async def setup_org_settings(session: AsyncSession, admin_role: Role):
    settings_service = SettingsService(session, role=admin_role)
    await settings_service.init_default_settings()


async def setup_workspace_defaults(session: AsyncSession, admin_role: Role):
    ws_service = WorkspaceService(session, role=admin_role)
    await ws_service.ensure_default_workspace()


async def setup_rbac_defaults(session: AsyncSession):
    """Seed system scopes and roles for RBAC."""
    try:
        result = await seed_all_system_data(session)
        logger.info("RBAC defaults seeded", **result)
    except Exception as e:
        logger.warning("Failed to seed RBAC defaults", error=str(e))
        # Don't fail startup if seeding fails - RBAC tables may not exist yet


# Catch-all exception handler to prevent stack traces from leaking
def _install_scim_exception_handlers(app: FastAPI) -> None:
    """Render failures on the SCIM paths as the specification's error envelope.

    Okta's SPEC suite reads error bodies, so the app-wide JSON shapes are not
    acceptable there. Each handler defers to the app-wide one off the SCIM
    paths, keeping the rest of the API unchanged.
    """

    async def _http_async(request: Request, exc: Exception) -> Response:
        if isinstance(exc, HTTPException) and is_scim_path(request):
            return scim_http_exception_handler(request, exc)
        return await http_exception_handler(request, exc)

    def _validation(request: Request, exc: Exception) -> Response:
        if isinstance(exc, RequestValidationError) and is_scim_path(request):
            return scim_validation_exception_handler(request, exc)
        return validation_exception_handler(request, exc)

    # Domain errors differ only in the status and scimType they render.
    scim_statuses: dict[type[Exception], tuple[int, str | None]] = {
        TracecatNotFoundError: (status.HTTP_404_NOT_FOUND, None),
        TracecatValidationError: (status.HTTP_400_BAD_REQUEST, "invalidValue"),
        TracecatConflictError: (status.HTTP_409_CONFLICT, None),
    }

    def _domain(exc_type: type[Exception]) -> Callable[[Request, Exception], Response]:
        status_code, scim_type = scim_statuses[exc_type]

        def handler(request: Request, exc: Exception) -> Response:
            if is_scim_path(request):
                return scim_error_response(
                    status_code=status_code, detail=str(exc), scim_type=scim_type
                )
            return tracecat_exception_handler(request, exc)

        return handler

    async def _database(request: Request, exc: Exception) -> Response:
        if is_scim_path(request) and is_connection_lost(exc):
            report_db_connection_lost(request, exc)
            response = scim_error_response(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=DB_CONNECTION_LOST_MESSAGE,
            )
            response.headers["Retry-After"] = str(
                DB_CONNECTION_LOST_RETRY_AFTER_SECONDS
            )
            return response
        if is_scim_path(request) and is_data_error(exc):
            return scim_error_response(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Request contains a value that cannot be stored",
                scim_type="invalidValue",
            )
        return await database_exception_handler(request, exc)

    def _authorization(request: Request, exc: Exception) -> Response:
        if is_scim_path(request):
            return scim_error_response(
                status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
            )
        return authorization_exception_handler(request, exc)

    def _scope_denied(request: Request, exc: Exception) -> Response:
        if is_scim_path(request):
            return _authorization(request, exc)
        return scope_denied_exception_handler(request, exc)

    async def _unexpected(request: Request, exc: Exception) -> Response:
        if not is_scim_path(request):
            return await generic_exception_handler(request, exc)
        # Filters and database errors carry directory identifiers; log the type only.
        logger.error(
            "Unexpected SCIM error",
            error_type=type(exc).__name__,
            role=ctx_role.get(),
            path=redact_url_secrets(request.url.path),
        )
        return scim_error_response(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred. Please try again later.",
        )

    app.add_exception_handler(Exception, _unexpected)
    for db_exc_type in (DBAPIError, *CONNECTION_LOST_ERRORS):
        app.add_exception_handler(db_exc_type, _database)
    app.add_exception_handler(TracecatAuthorizationError, _authorization)
    app.add_exception_handler(ScopeDeniedError, _scope_denied)
    app.add_exception_handler(
        ManagedResourceLockedError, managed_resource_locked_exception_handler
    )
    app.add_exception_handler(HTTPException, _http_async)
    app.add_exception_handler(RequestValidationError, _validation)
    for exc_type in scim_statuses:
        app.add_exception_handler(exc_type, _domain(exc_type))


def validation_exception_handler(request: Request, exc: Exception) -> Response:
    """Improves visiblity of 422 errors."""
    if not isinstance(exc, RequestValidationError):
        return ORJSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": str(exc)},
        )
    errors = exc.errors()
    try:
        ser_errors = serialize_validation_errors(errors)
        response = ORJSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": ser_errors},
        )
    except (ValueError, TypeError, RecursionError):
        # The rejected input is nested past the Python, pydantic-core or orjson
        # depth limit. Drop it so the request is still rejected with a 422.
        ser_errors = serialize_validation_errors(without_inputs(errors))
        response = ORJSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": ser_errors},
        )
    # A client error, not a server fault: WARNING keeps it out of ERROR counts.
    logger.warning(
        "API Model Validation error",
        method=request.method,
        path=redact_url_secrets(request.url.path),
        errors=without_inputs(ser_errors),
        **build_request_log_context(request),
    )
    return response


def fastapi_users_auth_exception_handler(request: Request, exc: Exception) -> Response:
    msg = str(exc)
    logger.warning(
        "Handling FastAPI Users exception",
        msg=msg,
        role=ctx_role.get(),
        params=redact_query_string(str(request.query_params)),
        path=redact_url_secrets(request.url.path),
        **build_request_log_context(request),
    )
    match exc:
        case InvalidEmailException():
            status_code = status.HTTP_400_BAD_REQUEST
        case _:
            status_code = status.HTTP_401_UNAUTHORIZED
    return ORJSONResponse(status_code=status_code, content={"detail": msg})


def entitlement_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle EntitlementRequired exceptions with a 403 Forbidden response."""
    if not isinstance(exc, EntitlementRequired):
        return ORJSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": str(exc)},
        )
    logger.warning(
        "Entitlement required",
        entitlement=exc.entitlement,
        path=redact_url_secrets(request.url.path),
    )
    return ORJSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "type": "EntitlementRequired",
            "message": str(exc),
            "detail": exc.detail,
        },
    )


def authorization_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle TracecatAuthorizationError exceptions with a 403 Forbidden response.

    Without this, authorization denials fall through to the generic
    TracecatException handler, which returns 500.

    The body is deliberately fixed. Subtypes such as TracecatRLSViolationError
    carry internal state (table, operation, org/workspace IDs) on ``detail``,
    and denial messages may embed identifiers, so nothing derived from the
    exception is serialized here. Subtypes that need a structured body must
    register their own handler with an explicitly chosen payload, as
    ScopeDeniedError does.
    """
    logger.warning(
        "Authorization denied",
        path=redact_url_secrets(request.url.path),
        role=ctx_role.get(),
        exception_type=type(exc).__name__,
        detail=exc.detail if isinstance(exc, TracecatException) else None,
        **build_request_log_context(request),
    )
    return ORJSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={"detail": "Forbidden"},
    )


def approver_not_allowed_exception_handler(
    request: Request, exc: Exception
) -> Response:
    """Answer 403 with why the decider may not decide this agent's tool calls.

    The messages are fixed text naming no ids, matching the fixed-body rule.
    """
    message = str(exc) if isinstance(exc, ApproverNotAllowedError) else "Forbidden"
    logger.info(
        "Refused approval decision",
        path=redact_url_secrets(request.url.path),
        role=ctx_role.get(),
    )
    return ORJSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content=ApproverNotAllowedResponse(
            detail=message, error=ApproverNotAllowedErrorBody(message=message)
        ).model_dump(),
    )


def managed_resource_locked_exception_handler(
    request: Request, exc: Exception
) -> Response:
    """Answer 403 when a caller tries to change a managed resource.

    The body tells the user why and what to do instead. It carries only the
    resource type, never names or ids, matching the fixed-body rule for
    authorization errors.
    """
    resource_type = (
        exc.resource_type if isinstance(exc, ManagedResourceLockedError) else None
    )
    logger.info(
        "Refused change to managed resource",
        path=redact_url_secrets(request.url.path),
        role=ctx_role.get(),
        resource_type=resource_type,
    )
    return ORJSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "detail": LOCKED_MESSAGE,
            "error": {
                "code": "managed_resource_locked",
                "message": LOCKED_MESSAGE,
                "resource_type": resource_type,
            },
        },
    )


def scope_denied_exception_handler(request: Request, exc: Exception) -> Response:
    """Handle ScopeDeniedError exceptions with a 403 Forbidden response.

    Returns a machine-readable error response with:
    - code: "insufficient_scope"
    - message: Human-readable error message
    - required_scopes: Scopes that were required for the operation
    - missing_scopes: Scopes that the user was missing
    """
    if not isinstance(exc, ScopeDeniedError):
        return ORJSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": str(exc)},
        )
    logger.warning(
        "Scope denied",
        required_scopes=exc.required_scopes,
        missing_scopes=exc.missing_scopes,
        path=redact_url_secrets(request.url.path),
        role=ctx_role.get(),
        **build_request_log_context(request),
    )
    return ORJSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "error": {
                "code": "insufficient_scope",
                "message": str(exc),
                "required_scopes": exc.required_scopes,
                "missing_scopes": exc.missing_scopes,
            }
        },
    )


def federation_signing_key_exception_handler(
    request: Request, exc: Exception
) -> Response:
    """Handle FederationSigningKeyError with a typed 503 instead of a 500."""
    logger.warning(
        "Workload identity signing key unavailable",
        error=str(exc),
        path=redact_url_secrets(request.url.path),
        **build_request_log_context(request),
    )
    message = (
        "Workload identity signing key is unavailable."
        if get_route_path(request.scope).startswith(WORKLOAD_IDENTITY_ISSUER_PREFIX)
        else str(exc)
    )
    detail = FederatedErrorDetail(kind="signing_key_unavailable", message=message)
    return ORJSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": detail.model_dump()},
    )


def feature_flag_dep(flag: FlagLike) -> Callable[..., None]:
    """Check if a feature flag is enabled."""

    def _is_feature_enabled() -> None:
        if not is_feature_enabled(flag):
            logger.debug("Feature flag is not enabled", flag=flag)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Feature not enabled"
            )
        logger.debug("Feature flag is enabled", flag=flag)

    return _is_feature_enabled


def _include_workspace_scoped_router(app: FastAPI, router: APIRouter) -> None:
    app.include_router(router, include_in_schema=False)
    app.include_router(
        router,
        prefix="/workspaces/{workspace_id}",
        dependencies=[Depends(require_workspace_id_path)],
    )


_SUPERUSER_USER_ROUTE_NAMES = frozenset({"users:user"})
_SUPERUSER_STEP_UP_USER_ROUTE_NAMES = frozenset(
    {"users:patch_user", "users:delete_user"}
)


def _users_router() -> APIRouter:
    """fastapi-users router whose superuser-only routes honor the platform admin IP allowlist.

    Changing or deleting another user also needs a recent security key
    verification, like the other privileged platform admin actions.
    """
    users_router = fastapi_users.get_users_router(UserRead, UserUpdate)
    # PATCH /users/me lives in tracecat.auth.router: the fastapi-users version
    # accepts email and password changes without the current password.
    users_router.routes = [
        route
        for route in users_router.routes
        if not (
            isinstance(route, APIRoute) and route.name == "users:patch_current_user"
        )
    ]
    for route in users_router.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.name in _SUPERUSER_USER_ROUTE_NAMES:
            route.dependencies.append(Depends(require_superuser))
        elif route.name in _SUPERUSER_STEP_UP_USER_ROUTE_NAMES:
            route.dependencies.append(Depends(require_superuser_step_up))
    return users_router


class HealthResponse(BaseModel):
    status: str


def root() -> HealthResponse:
    return HealthResponse(status="ok")


class AppInfo(BaseModel):
    public_app_url: str
    auth_allowed_types: list[AuthType]
    saml_enabled: bool
    saml_enforced: bool
    ee_multi_tenant: bool


async def info(session: AsyncDBSessionBypass) -> AppInfo:
    """Non-sensitive information about the platform, for frontend configuration."""

    keys = {"saml_enabled", "saml_enforced"}

    # Use default organization for platform-level settings.
    # Org-specific auth routing is handled by the /auth/discover endpoint.
    org_id = await get_default_organization_id(session)
    role = bootstrap_role(org_id)
    await set_rls_context_from_role(session, role)
    service = SettingsService(session, role=role)
    settings = await service.list_org_settings(keys=keys)
    keyvalues = {s.key: service.get_value(s) for s in settings}
    for key in keys:
        override_val = get_setting_override(key)
        if override_val is not None:
            keyvalues[key] = override_val
        else:
            keyvalues[key] = keyvalues.get(key, False)
    return AppInfo(
        public_app_url=config.TRACECAT__PUBLIC_APP_URL,
        auth_allowed_types=list(config.TRACECAT__AUTH_TYPES),
        saml_enabled=keyvalues["saml_enabled"],
        saml_enforced=keyvalues["saml_enforced"],
        ee_multi_tenant=config.TRACECAT__EE_MULTI_TENANT,
    )


async def get_app_version(role: UserOrServiceAccountRole) -> AppVersionRead:
    """Platform version and build details, for signed-in users and API keys."""
    del role
    return get_app_version_info()


async def check_health() -> HealthResponse:
    return HealthResponse(status="ok")


_OPENAPI_CACHE_HEADERS = {"Cache-Control": "public, max-age=300"}


def _walk_schema_routes(
    routes: list[BaseRoute],
    *,
    prefix: str = "",
    include_in_schema: bool = True,
    out: dict[str, set[str]],
) -> None:
    """Collect ``path -> methods`` without materializing lazy ``_IncludedRouter`` state."""
    for route in routes:
        if isinstance(route, _IncludedRouter):
            child_include = (
                include_in_schema and route.include_context.include_in_schema
            )
            if not child_include:
                continue
            _walk_schema_routes(
                route.original_router.routes,
                prefix=prefix + route.include_context.prefix,
                include_in_schema=child_include,
                out=out,
            )
        elif (
            isinstance(route, APIRoute)
            and include_in_schema
            and route.include_in_schema
        ):
            methods = {m.lower() for m in (route.methods or ())}
            if not methods:
                continue
            path_format = (
                compile_path(prefix + route.path)[1] if prefix else route.path_format
            )
            out.setdefault(path_format, set()).update(methods)


def _collect_runtime_schema_routes(
    app: FastAPI,
) -> tuple[dict[str, set[str]], list[tuple[BaseRoute, dict[str, set[str]]]]]:
    """Return all runtime schema ``path -> methods`` and each top-level route's slice."""
    all_routes: dict[str, set[str]] = {}
    top_level_slices: list[tuple[BaseRoute, dict[str, set[str]]]] = []
    for top_route in app.routes:
        route_slice: dict[str, set[str]] = {}
        _walk_schema_routes([top_route], out=route_slice)
        if route_slice:
            top_level_slices.append((top_route, route_slice))
            for path_format, methods in route_slice.items():
                all_routes.setdefault(path_format, set()).update(methods)
    return all_routes, top_level_slices


def _merge_partial_openapi(
    spec: dict[str, Any],
    partial_spec: dict[str, Any],
    missing_ops: dict[str, set[str]],
) -> str | None:
    """Merge missing operations and their components into ``spec``; return conflict key on mismatch."""
    spec_paths = spec["paths"]
    partial_paths = partial_spec.get("paths", {})
    for path_key, methods in missing_ops.items():
        incoming_ops = partial_paths.get(path_key)
        if not isinstance(incoming_ops, dict):
            return f"paths.{path_key}"
        target_ops = spec_paths.setdefault(path_key, {})
        for method in methods:
            if method not in incoming_ops:
                return f"paths.{path_key}.{method}"
            target_ops[method] = incoming_ops[method]

    partial_components = partial_spec.get("components")
    if isinstance(partial_components, dict):
        spec_components = spec.setdefault("components", {})
        if not isinstance(spec_components, dict):
            return "components"
        for section, incoming_map in partial_components.items():
            if not isinstance(incoming_map, dict):
                continue
            target_map = spec_components.setdefault(section, {})
            if not isinstance(target_map, dict):
                return f"components.{section}"
            for name, definition in incoming_map.items():
                if name in target_map:
                    if target_map[name] != definition:
                        return f"components.{section}.{name}"
                else:
                    target_map[name] = definition
    return None


def _build_prebuilt_openapi_bytes(
    app: FastAPI,
    spec_path: Path,
    runtime_root_path: str,
) -> bytes | None:
    """Load, trim/extend, and serialize ``spec_path`` once at startup for ``app``.

    Extra paths baked into the image that are not mounted on ``app`` (e.g. disabled
    auth flows) are removed. Missing paths mounted at runtime (e.g. API extensions
    or deployment-specific auth routes) are generated via ``get_openapi()`` for
    only those routes and merged strictly. Returns ``None`` (logging one warning)
    on any missing file, parse error, or component conflict so the handler falls
    back lazily to ``app.openapi()``.
    """
    try:
        raw = spec_path.read_bytes()
    except OSError as exc:
        logger.warning(
            "Prebuilt OpenAPI spec not available; falling back to in-process generation",
            path=str(spec_path),
            error=str(exc),
        )
        return None

    try:
        spec = orjson.loads(raw)
    except orjson.JSONDecodeError as exc:
        logger.warning(
            "Prebuilt OpenAPI spec could not be parsed; falling back to in-process generation",
            path=str(spec_path),
            error=str(exc),
        )
        return None

    if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict):
        logger.warning(
            "Prebuilt OpenAPI spec has invalid structure; falling back to in-process generation",
            path=str(spec_path),
        )
        return None

    try:
        runtime_routes, top_level_slices = _collect_runtime_schema_routes(app)
        spec_paths: dict[str, Any] = spec["paths"]

        # 1. Trim paths/methods baked into the image that are not mounted at runtime.
        dropped_paths = 0
        for baked_path in list(spec_paths.keys()):
            runtime_methods = runtime_routes.get(baked_path)
            if runtime_methods is None:
                del spec_paths[baked_path]
                dropped_paths += 1
                continue
            baked_ops = spec_paths[baked_path]
            if not isinstance(baked_ops, dict):
                del spec_paths[baked_path]
                dropped_paths += 1
                continue
            for method in list(baked_ops.keys()):
                if method not in runtime_methods:
                    del baked_ops[method]
            if not baked_ops:
                del spec_paths[baked_path]
                dropped_paths += 1

        # 2. Identify paths/methods mounted at runtime that are absent from the baked file.
        missing_ops: dict[str, set[str]] = {}
        added_paths = 0
        for path_key, runtime_methods in runtime_routes.items():
            baked_ops = spec_paths.get(path_key)
            if not isinstance(baked_ops, dict):
                missing_ops[path_key] = set(runtime_methods)
                added_paths += 1
                continue
            absent_methods = runtime_methods - set(baked_ops.keys())
            if absent_methods:
                missing_ops[path_key] = absent_methods

        if missing_ops:
            missing_top_routes = [
                top_route
                for top_route, route_slice in top_level_slices
                if any(
                    path_key in missing_ops and bool(methods & missing_ops[path_key])
                    for path_key, methods in route_slice.items()
                )
            ]
            partial_spec = get_openapi(
                title=app.title,
                version=app.version,
                openapi_version=app.openapi_version,
                routes=missing_top_routes,
                separate_input_output_schemas=app.separate_input_output_schemas,
            )
            if (
                conflict := _merge_partial_openapi(spec, partial_spec, missing_ops)
            ) is not None:
                logger.warning(
                    "Prebuilt OpenAPI spec merge conflict; falling back to in-process generation",
                    path=str(spec_path),
                    conflict=conflict,
                )
                return None

        if dropped_paths or missing_ops:
            spec["paths"] = sort_openapi_paths_by_tag(spec_paths)

        if runtime_root_path:
            spec["servers"] = [{"url": runtime_root_path}]
        else:
            spec.pop("servers", None)
        payload = orjson.dumps(spec)
    except Exception as exc:
        logger.warning(
            "Prebuilt OpenAPI spec preparation failed; falling back to in-process generation",
            path=str(spec_path),
            error=str(exc),
        )
        return None

    logger.info(
        "Prebuilt OpenAPI spec ready",
        path=str(spec_path),
        dropped_paths=dropped_paths,
        added_paths=added_paths,
        bytes=len(payload),
    )
    return payload


def _register_prebuilt_openapi_route(app: FastAPI) -> Callable[[], None]:
    """Register ``/openapi.json`` and return a startup loader to run after extensions mount."""
    spec_path = Path(config.TRACECAT__API_OPENAPI_SPEC_PATH)
    runtime_root_path = config.TRACECAT__API_ROOT_PATH
    prebuilt_bytes: bytes | None = None

    def load_at_startup() -> None:
        nonlocal prebuilt_bytes
        prebuilt_bytes = _build_prebuilt_openapi_bytes(
            app, spec_path, runtime_root_path
        )

    async def serve_prebuilt_openapi(_request: Request) -> Response:
        if prebuilt_bytes is not None:
            return Response(
                content=prebuilt_bytes,
                media_type="application/json",
                headers=_OPENAPI_CACHE_HEADERS,
            )
        return JSONResponse(app.openapi(), headers=_OPENAPI_CACHE_HEADERS)

    app.add_route(
        "/openapi.json",
        serve_prebuilt_openapi,
        methods=["GET"],
        include_in_schema=False,
    )
    return load_at_startup


def create_app(**kwargs) -> FastAPI:
    # uvicorn's access log writes the raw request path, which carries the
    # secret segment of webhook and ingest URLs.
    install_uvicorn_url_secret_redaction()
    if config.TRACECAT__ALLOW_ORIGINS is not None:
        allow_origins = config.TRACECAT__ALLOW_ORIGINS.split(",")
    else:
        allow_origins = ["*"]
    docs_enabled = config.TRACECAT__API_DOCS_ENABLED
    openapi_url = kwargs.pop("openapi_url", "/openapi.json" if docs_enabled else None)
    docs_url = kwargs.pop("docs_url", "/docs" if docs_enabled else None)
    redoc_url = kwargs.pop("redoc_url", "/redoc" if docs_enabled else None)
    app = FastAPI(
        title="Tracecat API",
        description=(
            "The open source AI automation platform for security teams and agents."
        ),
        summary="Tracecat API",
        version="1",
        terms_of_service="https://docs.google.com/document/d/e/2PACX-1vQvDe3SoVAPoQc51MgfGCP71IqFYX_rMVEde8zC4qmBCec5f8PLKQRdxa6tsUABT8gWAR9J-EVs2CrQ/pub",
        contact={"name": "Tracecat Founders", "email": "founders@tracecat.com"},
        license_info={
            "name": "AGPL-3.0",
            "url": "https://www.gnu.org/licenses/agpl-3.0.html",
        },
        openapi_url=openapi_url,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_tags=[
            {"name": "public", "description": "Public facing endpoints"},
            {"name": "workflows", "description": "Workflow management"},
            {"name": "actions", "description": "Action management"},
            {"name": "triggers", "description": "Workflow triggers"},
            {"name": "secrets", "description": "Secret management"},
            {
                "name": "variables",
                "description": "Workspace variable management",
            },
        ],
        servers=[{"url": config.TRACECAT__API_ROOT_PATH}],
        generate_unique_id_function=custom_generate_unique_id,
        lifespan=lifespan,
        default_response_class=ORJSONResponse,
        root_path=config.TRACECAT__API_ROOT_PATH,
        **kwargs,
    )
    app.state.logger = logger

    # Routers
    app.include_router(webhook_router)
    app.include_router(trigger_ingest_router)
    app.include_router(agent_channels_router)
    app.include_router(agent_channel_bots_public_router)
    app.include_router(agent_channel_links_router)
    app.include_router(agent_channel_users_router)
    app.include_router(workspaces_router)
    app.include_router(embedding_configuration_router)
    app.include_router(workspace_service_accounts_router)
    app.include_router(mcp_personal_access_tokens_router)
    app.include_router(mcp_access_router)
    _include_workspace_scoped_router(app, workflow_management_router)
    _include_workspace_scoped_router(app, workflow_events_router)
    _include_workspace_scoped_router(app, workflow_executions_workflow_router)
    _include_workspace_scoped_router(app, workflow_graph_router)
    _include_workspace_scoped_router(app, workflow_executions_router)
    _include_workspace_scoped_router(app, workflow_actions_router)
    _include_workspace_scoped_router(app, workflow_tags_router)
    _include_workspace_scoped_router(app, workflow_store_router)
    _include_workspace_scoped_router(app, managed_resources_router)
    _include_workspace_scoped_router(app, response_actions_router)
    _include_workspace_scoped_router(app, defend_router)
    _include_workspace_scoped_router(app, sync_operations_router)
    # EE references register first so POST /secrets/aws wins over /secrets/{secret_id}.
    _include_workspace_scoped_router(app, external_secrets_router)
    _include_workspace_scoped_router(app, workspace_secret_stores_router)
    _include_workspace_scoped_router(app, secrets_router)
    _include_workspace_scoped_router(app, variables_router)
    _include_workspace_scoped_router(app, content_pack_router)
    _include_workspace_scoped_router(app, tunnels_router)
    app.include_router(tunnel_gateway_router)
    app.include_router(tunnel_server_router)
    _include_workspace_scoped_router(app, schedules_router)
    _include_workspace_scoped_router(app, tags_router)
    app.include_router(users_router)
    app.include_router(org_router)
    app.include_router(invitations_router)
    app.include_router(org_service_accounts_router)
    app.include_router(agent_router)
    app.include_router(agent_catalog_router)
    app.include_router(agent_model_access_router)
    app.include_router(agent_custom_provider_router)
    app.include_router(agent_provider_key_router)
    app.include_router(agent_usage_router)
    _include_workspace_scoped_router(app, agent_workspace_router)
    _include_workspace_scoped_router(app, agent_usage_workspace_router)
    _include_workspace_scoped_router(app, agent_channels_management_router)
    _include_workspace_scoped_router(app, agent_channel_bots_router)
    _include_workspace_scoped_router(app, agent_preset_router)
    _include_workspace_scoped_router(app, agent_preset_tags_router)
    _include_workspace_scoped_router(app, agent_folders_router)
    _include_workspace_scoped_router(app, agent_tag_definitions_router)
    _include_workspace_scoped_router(app, agent_skill_router)
    _include_workspace_scoped_router(app, skill_folders_router)
    _include_workspace_scoped_router(app, skill_tag_definitions_router)
    _include_workspace_scoped_router(app, skill_tags_router)
    _include_workspace_scoped_router(app, agent_session_router)
    _include_workspace_scoped_router(app, agent_peer_groups_router)
    _include_workspace_scoped_router(app, approvals_router)
    app.include_router(admin_router)
    app.include_router(admin_agent_router, prefix="/admin")
    app.include_router(admin_build_router, prefix="/admin")
    app.include_router(admin_maintenance_router, prefix="/admin")
    app.include_router(admin_registry_router, prefix="/admin")
    app.include_router(admin_slack_app_router, prefix="/admin")
    _include_workspace_scoped_router(app, editor_router)
    app.include_router(registry_repos_router)
    app.include_router(registry_actions_router)
    app.include_router(org_settings_router)
    app.include_router(org_secrets_router)
    app.include_router(org_secret_stores_router)
    _include_workspace_scoped_router(app, tables_router)
    _include_workspace_scoped_router(app, overrides_router)
    _include_workspace_scoped_router(app, table_folders_router)
    _include_workspace_scoped_router(app, forms_router)
    _include_workspace_scoped_router(app, event_sources_router)
    _include_workspace_scoped_router(app, triggers_router)
    _include_workspace_scoped_router(app, trigger_runs_router)
    app.include_router(forms_intake_router)
    # Before cases_router: `/cases/{case_id}` would otherwise match its
    # `/cases/export-jobs` and `/cases/import-jobs` list routes.
    _include_workspace_scoped_router(app, case_transfer_router)
    _include_workspace_scoped_router(app, cases_router)
    _include_workspace_scoped_router(app, case_versions_router)
    _include_workspace_scoped_router(app, case_rows_router)
    _include_workspace_scoped_router(app, case_linked_cases_router)
    _include_workspace_scoped_router(app, case_fields_router)
    _include_workspace_scoped_router(app, case_tags_router)
    _include_workspace_scoped_router(app, case_tag_definitions_router)
    _include_workspace_scoped_router(app, case_views_router)
    _include_workspace_scoped_router(app, notification_subscriptions_router)
    _include_workspace_scoped_router(app, notification_send_router)
    app.include_router(notifications_router)
    app.include_router(notification_preferences_router)
    # Built-in session views register first so `/builtins` is not read as an ID.
    _include_workspace_scoped_router(app, agent_session_builtin_views_router)
    _include_workspace_scoped_router(app, agent_session_views_router)
    _include_workspace_scoped_router(app, workflow_run_views_router)
    _include_workspace_scoped_router(app, case_attachments_router)
    _include_workspace_scoped_router(app, case_dropdowns_router)
    _include_workspace_scoped_router(app, case_dropdown_values_router)
    _include_workspace_scoped_router(app, case_durations_router)
    _include_workspace_scoped_router(app, workflow_folders_router)
    app.include_router(integrations_oauth_router)
    _include_workspace_scoped_router(app, integrations_router)
    _include_workspace_scoped_router(app, providers_router)
    _include_workspace_scoped_router(app, mcp_router)
    app.include_router(mcp_oidc_router)
    app.include_router(workload_identity_router)
    app.include_router(workload_identity_internal_router)
    app.include_router(feature_flags_router)
    app.include_router(vcs_router)
    # RBAC routers - user scopes + role listing + user role assignments are always included (OSS)
    app.include_router(user_scopes_router)
    app.include_router(rbac_roles_read_router)
    app.include_router(rbac_user_assignments_router)

    # EE-only RBAC management endpoints - gated by RBAC entitlement
    from tracecat_ee.rbac.router import (
        assignments_router as rbac_assignments_router,
    )
    from tracecat_ee.rbac.router import (
        groups_router as rbac_groups_router,
    )
    from tracecat_ee.rbac.router import (
        roles_router as rbac_roles_router,
    )
    from tracecat_ee.rbac.router import (
        scopes_router as rbac_scopes_router,
    )

    app.include_router(rbac_scopes_router)
    app.include_router(rbac_roles_router)
    app.include_router(rbac_groups_router)
    app.include_router(rbac_assignments_router)

    # EE-only SCIM connection and mapping administration - gated by RBAC entitlement
    app.include_router(scim_connections_router)
    app.include_router(scim_mappings_router)
    # The protocol surface authenticates with a connection token, so it carries
    # no session dependency and is mounted unguarded by the org gate.
    app.include_router(scim_protocol_router)
    app.include_router(
        _users_router(),
        prefix="/users",
        tags=["users"],
        dependencies=[Depends(authenticated_user_only)],
    )
    if AuthType.BASIC in config.TRACECAT__AUTH_TYPES:
        app.include_router(
            fastapi_users.get_auth_router(auth_backend),
            prefix="/auth",
            tags=["auth"],
        )
        app.include_router(
            fastapi_users.get_register_router(UserRead, UserCreate),
            prefix="/auth",
            tags=["auth"],
        )
        app.include_router(
            fastapi_users.get_reset_password_router(),
            prefix="/auth",
            tags=["auth"],
        )
        app.include_router(
            fastapi_users.get_verify_router(UserRead),
            prefix="/auth",
            tags=["auth"],
        )

    if oidc_auth_type_enabled():
        oauth_client = create_platform_oauth_client()
        # This is the frontend URL that the user will be redirected to after authenticating
        redirect_url = f"{config.TRACECAT__PUBLIC_APP_URL}/auth/oauth/callback"
        logger.info("OAuth redirect URL", url=redirect_url)
        app.include_router(
            fastapi_users.get_oauth_router(
                oauth_client,
                auth_backend,
                get_user_auth_secret(),
                # XXX(security): See https://fastapi-users.github.io/fastapi-users/13.0/configuration/oauth/#existing-account-association
                associate_by_email=True,
                is_verified_by_default=True,
                # Points the user back to the login page
                redirect_url=redirect_url,
            ),
            prefix="/auth/oauth",
            tags=["auth"],
            dependencies=[require_any_auth_type_enabled([AuthType.OIDC])],
        )
    # Keep SAML auth-type checks on endpoint handlers, not the entire router.
    # The ACS callback resolves org context from RelayState, so requiring
    # query/cookie org context at router level can block legitimate IdP callbacks.
    app.include_router(saml_router)
    app.include_router(mfa_router)
    app.include_router(auth_discovery_router)
    app.include_router(public_branding_router)
    app.include_router(branding_router)

    if AuthType.BASIC not in config.TRACECAT__AUTH_TYPES:
        # Need basic auth router for `logout` endpoint
        app.include_router(
            fastapi_users.get_logout_router(auth_backend),
            prefix="/auth",
            tags=["auth"],
        )

    # Built-ins mount before extensions so the shadow check covers them.
    app.add_api_route("/", root, methods=["GET"], include_in_schema=False)
    app.add_api_route("/info", info, methods=["GET"], include_in_schema=False)
    app.add_api_route("/health", check_health, methods=["GET"], tags=["public"])
    app.add_api_route("/version", get_app_version, methods=["GET"], tags=["info"])
    validate_prebuilt_openapi: Callable[[], None] | None = None
    if not docs_enabled and openapi_url is None:
        validate_prebuilt_openapi = _register_prebuilt_openapi_route(app)
    include_api_extension_routers(app)
    if validate_prebuilt_openapi is not None:
        validate_prebuilt_openapi()
    get_channel_bot_admin()  # Fail startup on two installed channel bot admins.

    # Exception handlers
    app.add_exception_handler(Exception, generic_exception_handler)
    app.add_exception_handler(
        AuthPoolExhaustedError,
        auth_pool_exhausted_exception_handler,
    )
    for db_exc_type in (DBAPIError, *CONNECTION_LOST_ERRORS):
        app.add_exception_handler(db_exc_type, database_exception_handler)
    app.add_exception_handler(TracecatException, tracecat_exception_handler)
    app.add_exception_handler(TableRowError, table_row_exception_handler)
    app.add_exception_handler(FormError, form_error_handler)
    app.add_exception_handler(TriggerError, trigger_error_handler)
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
    app.add_exception_handler(
        FastAPIUsersException,
        fastapi_users_auth_exception_handler,
    )
    app.add_exception_handler(EntitlementRequired, entitlement_exception_handler)
    # Registered before ScopeDeniedError for readability only; Starlette dispatches
    # on the exception MRO, so the subclass handler still wins.
    app.add_exception_handler(
        TracecatAuthorizationError, authorization_exception_handler
    )
    app.add_exception_handler(ScopeDeniedError, scope_denied_exception_handler)
    app.add_exception_handler(
        ApproverNotAllowedError, approver_not_allowed_exception_handler
    )
    app.add_exception_handler(
        FederationSigningKeyError, federation_signing_key_exception_handler
    )
    app.add_exception_handler(HTTPException, http_exception_handler)
    # SCIM paths answer with the spec's error envelope, so their handlers wrap
    # the app-wide ones rather than replacing them.
    _install_scim_exception_handlers(app)

    # Middleware
    # Innermost, so it catches errors on secret-bearing URLs before Starlette's
    # server-error layer re-raises them to uvicorn, and its 500 still passes
    # through the security-header and CORS layers.
    app.add_middleware(URLSecretErrorMiddleware)
    app.add_middleware(RequestLoggingMiddleware)
    if config.TRACECAT__APP_ENV != "development":
        app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[TRACE_ID_HEADER, TRACE_SAMPLED_HEADER],
    )
    # Added last so it wraps the BaseHTTPMiddleware layers and sees the
    # server's own disconnect message. The UI aborts superseded searches.
    app.add_middleware(
        CancelOnDisconnectMiddleware, path_suffixes=CASE_SEARCH_PATH_SUFFIXES
    )
    instrument_fastapi_app(app, service_name="tracecat-api")

    def openapi() -> dict[str, Any]:
        if (schema := app.openapi_schema) is None:
            schema = FastAPI.openapi(app)
            schema["paths"] = sort_openapi_paths_by_tag(schema.get("paths", {}))
            app.openapi_schema = schema
        return schema

    app.openapi = openapi

    logger.info(
        "App started",
        env=config.TRACECAT__APP_ENV,
        origins=allow_origins,
        auth_types=config.TRACECAT__AUTH_TYPES,
    )
    return app


initialize_api_sentry_from_environment()
app = create_app()
