"""Platform settings endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from tracecat.audit.service import (
    AuditService,
    AuditWebhookNotConfiguredError,
    AuditWebhookUrlNotAllowedError,
)
from tracecat.auth.credentials import SuperuserRole, SuperuserStepUpRole
from tracecat.auth.ip_allowlist_enforcement import (
    check_ip_against_allowlists,
    clear_ip_allowlist_cache,
    ensure_allowlist_admits_caller,
)
from tracecat.auth.mfa.policy import clear_mfa_policy_cache
from tracecat.auth.mfa.schemas import MfaPolicyRead, MfaPolicyUpdate
from tracecat.db.dependencies import AsyncDBSessionBypass
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.exceptions import TracecatValidationError
from tracecat.settings.schemas import (
    AuditCustomPayloadReveal,
    AuditWebhookTestResult,
    IPAllowlistCheckRequest,
    IPAllowlistCheckResult,
)
from tracecat.settings.service import resolve_audit_webhook_header_patch
from tracecat_ee.admin.settings.schemas import (
    PlatformAuditSettingsRead,
    PlatformAuditSettingsUpdate,
    PlatformRegistrySettingsRead,
    PlatformRegistrySettingsUpdate,
    PlatformSecuritySettingsRead,
    PlatformSecuritySettingsUpdate,
)
from tracecat_ee.admin.settings.service import AdminSettingsService

router = APIRouter(prefix="/settings", tags=["admin:settings"])


@router.get("/audit", response_model=PlatformAuditSettingsRead)
async def get_audit_settings(
    role: SuperuserRole,
    session: AsyncDBSessionBypass,
) -> PlatformAuditSettingsRead:
    """Get platform audit settings."""
    service = AdminSettingsService(session, role)
    return await service.get_audit_settings()


@router.patch("/audit", response_model=PlatformAuditSettingsRead)
async def update_audit_settings(
    role: SuperuserStepUpRole,
    session: AsyncDBSessionBypass,
    params: PlatformAuditSettingsUpdate,
) -> PlatformAuditSettingsRead:
    """Update platform audit settings."""
    service = AdminSettingsService(session, role)
    try:
        return await service.update_audit_settings(params)
    except TracecatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


@router.post("/audit/custom-payload/reveal", response_model=AuditCustomPayloadReveal)
async def reveal_audit_custom_payload(
    role: SuperuserStepUpRole,
    session: AsyncDBSessionBypass,
) -> AuditCustomPayloadReveal:
    """Explicitly reveal the stored platform audit webhook custom JSON payload."""
    service = AdminSettingsService(session, role)
    _, _, _, payload = await service.get_stored_audit_webhook_secrets()
    return AuditCustomPayloadReveal(audit_webhook_custom_payload=payload)


@router.post("/audit/test", response_model=AuditWebhookTestResult)
async def test_audit_webhook(
    role: SuperuserStepUpRole,
    params: PlatformAuditSettingsUpdate,
) -> AuditWebhookTestResult:
    """Probe the submitted platform audit webhook configuration."""
    submitted_url = (params.audit_webhook_url or "").strip()
    if not submitted_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Audit webhook is not configured",
        )
    resolved = params
    needs_stored_headers = "audit_webhook_custom_headers" not in params.model_fields_set
    needs_stored_payload = "audit_webhook_custom_payload" not in params.model_fields_set
    if needs_stored_headers or needs_stored_payload:
        # Read stored secrets in a short-lived session and release it before
        # starting the outbound HTTP probe. Only reuse stored secrets when the
        # probe targets the saved webhook URL so they cannot be redirected.
        async with get_async_session_bypass_rls_context_manager() as session:
            service = AdminSettingsService(session, role)
            (
                stored_url,
                stored_headers,
                failed,
                stored_payload,
            ) = await service.get_stored_audit_webhook_secrets()
        same_target = stored_url is not None and stored_url == submitted_url
        has_stored_headers = bool(stored_headers) or failed
        if (
            not same_target
            and has_stored_headers
            and params.audit_webhook_custom_header_patch is not None
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot reuse stored audit webhook headers when testing a different URL",
            )
        updates: dict[str, object] = {}
        if needs_stored_headers:
            if params.audit_webhook_custom_header_patch is not None:
                updates["audit_webhook_custom_headers"] = (
                    resolve_audit_webhook_header_patch(
                        stored_headers if same_target else None,
                        params.audit_webhook_custom_header_patch,
                        decryption_failed=failed if same_target else False,
                    )
                )
                updates["audit_webhook_custom_header_patch"] = None
            elif same_target:
                updates["audit_webhook_custom_headers"] = stored_headers
        if needs_stored_payload and same_target:
            updates["audit_webhook_custom_payload"] = stored_payload
        if updates:
            resolved = params.model_copy(update=updates)
    try:
        return await AuditService.probe_webhook(
            sink="platform",
            organization_id=None,
            role=role,
            settings=resolved,
        )
    except AuditWebhookNotConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Audit webhook is not configured",
        ) from exc
    except AuditWebhookUrlNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Audit webhook URL is not allowed",
        ) from exc


@router.get("/registry", response_model=PlatformRegistrySettingsRead)
async def get_registry_settings(
    role: SuperuserRole,
    session: AsyncDBSessionBypass,
) -> PlatformRegistrySettingsRead:
    """Get platform registry settings."""
    service = AdminSettingsService(session, role)
    return await service.get_registry_settings()


@router.patch("/registry", response_model=PlatformRegistrySettingsRead)
async def update_registry_settings(
    role: SuperuserStepUpRole,
    session: AsyncDBSessionBypass,
    params: PlatformRegistrySettingsUpdate,
) -> PlatformRegistrySettingsRead:
    """Update platform registry settings."""
    service = AdminSettingsService(session, role)
    return await service.update_registry_settings(params)


@router.get("/security", response_model=PlatformSecuritySettingsRead)
async def get_security_settings(
    role: SuperuserRole,
    session: AsyncDBSessionBypass,
) -> PlatformSecuritySettingsRead:
    """Get the platform admin IP allowlist."""
    service = AdminSettingsService(session, role)
    return await service.get_security_settings()


@router.patch("/security", response_model=PlatformSecuritySettingsRead)
async def update_security_settings(
    role: SuperuserStepUpRole,
    session: AsyncDBSessionBypass,
    params: PlatformSecuritySettingsUpdate,
) -> PlatformSecuritySettingsRead:
    """Update the platform admin IP allowlist.

    Enabling a non-empty allowlist that excludes the caller's own IP is
    rejected so a platform admin cannot lock themselves out.
    """
    ensure_allowlist_admits_caller(
        enabled=params.ip_allowlist_enabled, cidrs=params.cidrs
    )
    service = AdminSettingsService(session, role)
    result = await service.update_security_settings(params)
    clear_ip_allowlist_cache()
    return result


@router.get("/security/mfa", response_model=MfaPolicyRead)
async def get_mfa_settings(
    role: SuperuserRole,
    session: AsyncDBSessionBypass,
) -> MfaPolicyRead:
    """Whether platform admins must sign in with a security key."""
    service = AdminSettingsService(session, role)
    return await service.get_mfa_settings()


@router.patch("/security/mfa", response_model=MfaPolicyRead)
async def update_mfa_settings(
    role: SuperuserStepUpRole,
    session: AsyncDBSessionBypass,
    params: MfaPolicyUpdate,
) -> MfaPolicyRead:
    """Require a security key at sign-in for platform admins.

    ``TRACECAT__PLATFORM_ADMIN_MFA_BYPASS`` is the break-glass override.
    """
    service = AdminSettingsService(session, role)
    try:
        result = await service.update_mfa_settings(params)
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    clear_mfa_policy_cache()
    return result


@router.post("/security/ip-allowlist/check", response_model=IPAllowlistCheckResult)
async def check_ip_allowlist(
    role: SuperuserRole,
    session: AsyncDBSessionBypass,
    params: IPAllowlistCheckRequest,
) -> IPAllowlistCheckResult:
    """Report whether an IP address is admitted by the saved platform admin allowlist."""
    service = AdminSettingsService(session, role)
    saved = await service.get_security_settings()
    return check_ip_against_allowlists(
        params.ip_address,
        enabled=saved.ip_allowlist_enabled,
        allowlists=saved.ip_allowlists,
    )
