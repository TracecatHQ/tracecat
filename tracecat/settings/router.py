from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.audit.service import (
    AuditService,
    AuditWebhookNotConfiguredError,
    AuditWebhookUrlNotAllowedError,
)
from tracecat.auth.dependencies import OrgActorRole, OrgUserRole
from tracecat.auth.enums import AuthType
from tracecat.auth.ip_allowlist_enforcement import (
    check_ip_against_allowlists,
    clear_ip_allowlist_cache,
    ensure_allowlist_admits_caller,
)
from tracecat.auth.mfa.constants import ORG_MFA_REQUIRED_KEY
from tracecat.auth.mfa.policy import (
    clear_mfa_policy_cache,
    ensure_can_enable_mfa_policy,
)
from tracecat.auth.mfa.schemas import MfaPolicyRead, MfaPolicyUpdate
from tracecat.auth.mfa.webauthn import webauthn_unavailable_reason
from tracecat.auth.session_policy import (
    ORG_SESSION_MAX_AGE_KEY,
    clear_session_policy_cache,
)
from tracecat.authz.controls import require_scope
from tracecat.config import SAML_PUBLIC_ACS_URL
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.models import OrganizationDomain
from tracecat.exceptions import TracecatValidationError
from tracecat.headers import header_names_from_mapping
from tracecat.identifiers import OrganizationID
from tracecat.settings.schemas import (
    AgentOtelSettingsRead,
    AgentOtelSettingsUpdate,
    AgentSettingsRead,
    AgentSettingsUpdate,
    AppSettingsRead,
    AppSettingsUpdate,
    AuditCustomPayloadReveal,
    AuditSettingsRead,
    AuditSettingsUpdate,
    AuditWebhookTestResult,
    BrandingSettingsRead,
    BrandingSettingsUpdate,
    GitSettingsRead,
    GitSettingsUpdate,
    IPAllowlistCheckRequest,
    IPAllowlistCheckResult,
    SAMLSettingsRead,
    SAMLSettingsUpdate,
    SecuritySettingsRead,
    SecuritySettingsUpdate,
    SessionPolicyRead,
    SessionPolicyUpdate,
    SettingCreate,
    SettingUpdate,
    parse_stored_ip_allowlists,
    payload_keys_from_mapping,
)
from tracecat.settings.service import (
    AUDIT_SETTINGS_KEYS,
    AgentOtelEndpointNotAllowedError,
    SettingsService,
    resolve_audit_webhook_header_patch,
)
from tracecat.tiers.entitlements import check_entitlement
from tracecat.tiers.enums import Entitlement

router = APIRouter(prefix="/settings", tags=["settings"])

# NOTE: We expose settings groups
# We don't need create or delete endpoints as we only need to read/update settings.
# For M2M, we use the service directly.


async def check_other_auth_enabled(
    _service: SettingsService, auth_type: AuthType
) -> None:
    """Check if at least one other auth type is enabled."""
    if auth_type is not AuthType.SAML:
        return
    if any(
        candidate_auth_type in config.TRACECAT__AUTH_TYPES
        for candidate_auth_type in (
            AuthType.BASIC,
            AuthType.OIDC,
        )
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="At least one other auth type must be enabled",
    )


async def _organization_has_active_domain(
    *, session: AsyncSession, organization_id: OrganizationID
) -> bool:
    stmt = (
        select(OrganizationDomain.id)
        .where(
            OrganizationDomain.organization_id == organization_id,
            OrganizationDomain.is_active.is_(True),
        )
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def check_saml_domain_prerequisites(
    *, session: AsyncSession, role: OrgUserRole, params: SAMLSettingsUpdate
) -> None:
    """Enforce domain guardrails for multi-tenant SAML enablement.

    In multi-tenant mode, enabling SAML must require at least one active
    organization domain. This prevents org enrollment on arbitrary email domains
    when SAML assertions are accepted.
    """
    if not config.TRACECAT__EE_MULTI_TENANT:
        return

    fields_set = params.model_fields_set
    enabling_saml = "saml_enabled" in fields_set and params.saml_enabled
    if not enabling_saml:
        return

    organization_id = role.organization_id
    if organization_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No organization context",
        )

    if await _organization_has_active_domain(
        session=session, organization_id=organization_id
    ):
        return

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=(
            "At least one active organization domain is required before enabling "
            "SAML in multi-tenant mode"
        ),
    )


@router.get("/git", response_model=GitSettingsRead)
@require_scope("org:settings:read")
async def get_git_settings(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> GitSettingsRead:
    await check_entitlement(session, role, Entitlement.CUSTOM_REGISTRY)
    service = SettingsService(session, role)
    keys = GitSettingsRead.keys()
    settings = await service.list_org_settings(keys=keys)
    settings_dict, _ = service.get_values_with_decryption_fallback(settings)
    return GitSettingsRead(**settings_dict)


@router.patch("/git", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:settings:update")
async def update_git_settings(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
    params: GitSettingsUpdate,
) -> None:
    await check_entitlement(session, role, Entitlement.CUSTOM_REGISTRY)
    service = SettingsService(session, role)
    await service.update_git_settings(params)


@router.get("/saml", response_model=SAMLSettingsRead)
@require_scope("org:settings:read")
async def get_saml_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> SAMLSettingsRead:
    service = SettingsService(session, role)

    # Exclude read-only keys
    keys = SAMLSettingsRead.keys(exclude={"saml_sp_acs_url", "decryption_failed_keys"})
    settings = await service.list_org_settings(keys=keys)
    settings_dict, decryption_failed_keys = service.get_values_with_decryption_fallback(
        settings
    )

    # Public ACS url
    return SAMLSettingsRead(
        **settings_dict,
        saml_sp_acs_url=SAML_PUBLIC_ACS_URL,
        decryption_failed_keys=decryption_failed_keys,
    )


@router.patch("/saml", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:settings:update")
async def update_saml_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: SAMLSettingsUpdate,
) -> None:
    service = SettingsService(session, role)
    await check_saml_domain_prerequisites(session=session, role=role, params=params)
    if not params.saml_enabled:
        await check_other_auth_enabled(service, AuthType.SAML)
    await service.update_saml_settings(params)


@router.get("/app", response_model=AppSettingsRead)
@require_scope("org:settings:read")
async def get_app_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> AppSettingsRead:
    service = SettingsService(session, role)
    keys = AppSettingsRead.keys()
    settings = await service.list_org_settings(keys=keys)
    settings_dict, _ = service.get_values_with_decryption_fallback(settings)
    return AppSettingsRead(**settings_dict)


@router.patch("/app", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:settings:update")
async def update_app_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AppSettingsUpdate,
) -> None:
    service = SettingsService(session, role)
    await service.update_app_settings(params)


@router.get("/branding", response_model=BrandingSettingsRead)
@require_scope("org:settings:read")
async def get_branding_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> BrandingSettingsRead:
    service = SettingsService(session, role)
    settings = await service.list_org_settings(keys=BrandingSettingsRead.keys())
    settings_dict = {s.key: service.get_value(s) for s in settings}
    return BrandingSettingsRead.model_validate(
        {k: v for k, v in settings_dict.items() if v is not None}
    )


@router.patch("/branding", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:settings:update")
async def update_branding_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: BrandingSettingsUpdate,
) -> None:
    await check_entitlement(session, role, Entitlement.CUSTOM_BRANDING)
    service = SettingsService(session, role)
    await service.update_branding_settings(params)


@router.get("/audit", response_model=AuditSettingsRead)
@require_scope("org:settings:read")
async def get_audit_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> AuditSettingsRead:
    service = SettingsService(session, role)
    settings = await service.list_org_settings(keys=AUDIT_SETTINGS_KEYS)
    settings_dict, decryption_failed_keys = service.get_values_with_decryption_fallback(
        settings
    )
    stored_headers = settings_dict.pop("audit_webhook_custom_headers", None)
    stored_payload = settings_dict.pop("audit_webhook_custom_payload", None)
    return AuditSettingsRead(
        **settings_dict,
        audit_webhook_custom_header_names=header_names_from_mapping(stored_headers),
        audit_webhook_custom_payload_keys=payload_keys_from_mapping(stored_payload),
        decryption_failed_keys=decryption_failed_keys,
    )


@router.patch("/audit", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:settings:update")
async def update_audit_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AuditSettingsUpdate,
) -> None:
    service = SettingsService(session, role)
    try:
        await service.update_audit_settings(params)
    except TracecatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


@router.post("/audit/custom-payload/reveal", response_model=AuditCustomPayloadReveal)
@require_scope("org:settings:update")
async def reveal_audit_custom_payload(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> AuditCustomPayloadReveal:
    """Explicitly reveal the stored audit webhook custom JSON payload."""
    service = SettingsService(session, role)
    payload = await service.reveal_audit_webhook_custom_payload()
    return AuditCustomPayloadReveal(audit_webhook_custom_payload=payload)


@router.get("/security", response_model=SecuritySettingsRead)
@require_scope("org:settings:read")
async def get_security_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> SecuritySettingsRead:
    service = SettingsService(session, role)
    return await _load_security_settings(service)


async def _load_security_settings(service: SettingsService) -> SecuritySettingsRead:
    settings = await service.list_org_settings(keys=SecuritySettingsRead.keys())
    settings_dict = {s.key: service.get_value(s) for s in settings}
    return SecuritySettingsRead(
        ip_allowlist_enabled=bool(settings_dict.get("ip_allowlist_enabled", False)),
        ip_allowlists=parse_stored_ip_allowlists(settings_dict.get("ip_allowlists")),
    )


@router.get("/security/mfa", response_model=MfaPolicyRead)
@require_scope("org:settings:read")
async def get_mfa_policy(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> MfaPolicyRead:
    """Whether members must sign in with a security key."""
    service = SettingsService(session, role)
    setting = await service.get_org_setting(ORG_MFA_REQUIRED_KEY)
    reason = webauthn_unavailable_reason()
    return MfaPolicyRead(
        mfa_required=setting is not None and service.get_value(setting) is True,
        webauthn_available=reason is None,
        webauthn_unavailable_reason=reason,
    )


@router.patch("/security/mfa", response_model=MfaPolicyRead)
@require_scope("org:settings:update")
async def update_mfa_policy(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: MfaPolicyUpdate,
) -> MfaPolicyRead:
    """Require (or stop requiring) a security key at sign-in for all members.

    Applies to password, OIDC, and SAML sign-in. Members without a key must
    register one before they can continue. The caller must already have one.
    """
    if params.mfa_required:
        if role.user_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A user is required to enable this setting",
            )
        try:
            await ensure_can_enable_mfa_policy(session, role.user_id)
        except TracecatValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
            ) from e
    service = SettingsService(session, role)
    if setting := await service.get_org_setting(ORG_MFA_REQUIRED_KEY):
        await service.update_org_setting(
            setting, SettingUpdate(value=params.mfa_required)
        )
    else:
        await service.create_org_setting(
            SettingCreate(
                key=ORG_MFA_REQUIRED_KEY,
                value=params.mfa_required,
                is_sensitive=False,
            )
        )
    clear_mfa_policy_cache()
    return await get_mfa_policy(role=role, session=session)


@router.get("/security/session-policy", response_model=SessionPolicyRead)
@require_scope("org:settings:read")
async def get_session_policy(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> SessionPolicyRead:
    """How long members of the organization stay signed in."""
    service = SettingsService(session, role)
    setting = await service.get_org_setting(ORG_SESSION_MAX_AGE_KEY)
    value = service.get_value(setting) if setting is not None else None
    return SessionPolicyRead(
        session_max_age_seconds=value
        if isinstance(value, int) and not isinstance(value, bool)
        else None,
        platform_max_age_seconds=config.SESSION_EXPIRE_TIME_SECONDS,
    )


@router.patch("/security/session-policy", response_model=SessionPolicyRead)
@require_scope("org:settings:update")
async def update_session_policy(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: SessionPolicyUpdate,
) -> SessionPolicyRead:
    """Set or remove the organization's maximum sign-in session length.

    A member of several organizations gets the shortest limit any of them
    sets. Sessions already older than the new limit end on their next request.
    """
    max_age = params.session_max_age_seconds
    if max_age is not None and max_age > config.SESSION_EXPIRE_TIME_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Session length cannot exceed the platform limit of "
                f"{config.SESSION_EXPIRE_TIME_SECONDS} seconds"
            ),
        )
    service = SettingsService(session, role)
    if setting := await service.get_org_setting(ORG_SESSION_MAX_AGE_KEY):
        await service.update_org_setting(setting, SettingUpdate(value=max_age))
    elif max_age is not None:
        await service.create_org_setting(
            SettingCreate(
                key=ORG_SESSION_MAX_AGE_KEY,
                value=max_age,
                is_sensitive=False,
            )
        )
    clear_session_policy_cache()
    return await get_session_policy(role=role, session=session)


@router.patch("/security", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:settings:update")
async def update_security_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: SecuritySettingsUpdate,
) -> None:
    """Update the organization IP allowlist.

    Enabling a non-empty allowlist that excludes the caller's own IP is
    rejected so an admin cannot lock themselves out of the organization.
    """
    ensure_allowlist_admits_caller(
        enabled=params.ip_allowlist_enabled, cidrs=params.cidrs
    )
    service = SettingsService(session, role)
    await service.update_security_settings(params)
    clear_ip_allowlist_cache()


@router.post("/security/ip-allowlist/check", response_model=IPAllowlistCheckResult)
@require_scope("org:settings:read")
async def check_ip_allowlist(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: IPAllowlistCheckRequest,
) -> IPAllowlistCheckResult:
    """Report whether an IP address is admitted by the saved allowlist."""
    service = SettingsService(session, role)
    saved = await _load_security_settings(service)
    return check_ip_against_allowlists(
        params.ip_address,
        enabled=saved.ip_allowlist_enabled,
        allowlists=saved.ip_allowlists,
    )


@router.post("/audit/test", response_model=AuditWebhookTestResult)
@require_scope("org:settings:update")
async def test_audit_webhook(
    *,
    role: OrgUserRole,
    params: AuditSettingsUpdate,
) -> AuditWebhookTestResult:
    """Probe the submitted audit webhook configuration with a marked test event."""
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
        async with SettingsService.with_session(role=role) as service:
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
            sink="organization",
            organization_id=role.organization_id,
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


@router.get("/agent", response_model=AgentSettingsRead)
@require_scope("org:settings:read")
async def get_agent_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> AgentSettingsRead:
    service = SettingsService(session, role)
    keys = AgentSettingsRead.keys()
    settings = await service.list_org_settings(keys=keys)
    settings_dict, _ = service.get_values_with_decryption_fallback(settings)
    return AgentSettingsRead(**settings_dict)


@router.patch("/agent", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:settings:update")
async def update_agent_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentSettingsUpdate,
) -> None:
    service = SettingsService(session, role)
    await service.update_agent_settings(params)


@router.get("/agent-otel", response_model=AgentOtelSettingsRead)
@require_scope("org:settings:read")
async def get_agent_otel_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> AgentOtelSettingsRead:
    service = SettingsService(session, role)
    keys = AgentOtelSettingsRead.keys()
    settings = await service.list_org_settings(keys=keys)
    settings_dict, _ = service.get_values_with_decryption_fallback(settings)
    return AgentOtelSettingsRead(**settings_dict)


@router.patch("/agent-otel", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("org:settings:update")
async def update_agent_otel_settings(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentOtelSettingsUpdate,
) -> None:
    service = SettingsService(session, role)
    try:
        await service.update_agent_otel_settings(params)
    except AgentOtelEndpointNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Agent OTel endpoint is not allowed",
        ) from exc
