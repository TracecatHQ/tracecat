import os
import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any

import orjson
from async_lru import alru_cache
from cryptography.fernet import InvalidToken
from pydantic import BaseModel, SecretStr
from pydantic_core import to_jsonable_python
from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.api.common import get_default_organization_id
from tracecat.audit.logger import audit_log
from tracecat.audit.service import clear_audit_setting_cache
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.common import UNSET
from tracecat.contexts import ctx_role, ctx_session
from tracecat.db.engine import (
    SupportsExecute,
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.errors import is_unique_violation
from tracecat.db.locks import lock_audit_webhook_settings
from tracecat.db.models import OrganizationMembership, OrganizationSetting
from tracecat.db.rls import set_rls_context_from_role
from tracecat.exceptions import TracecatConflictError, TracecatValidationError
from tracecat.headers import HeaderPatch, merge_header_patch
from tracecat.identifiers import OrganizationID, WorkspaceID
from tracecat.logger import logger
from tracecat.network import DisallowedUrlError, validate_url_resolves_public_async
from tracecat.secrets.encryption import decrypt_value, encrypt_value
from tracecat.service import BaseOrgService
from tracecat.settings.constants import SENSITIVE_SETTINGS_KEYS
from tracecat.settings.schemas import (
    AgentOtelSettingsUpdate,
    AgentSettingsUpdate,
    AppSettingsUpdate,
    AuditSettingsUpdate,
    BaseSettingsGroup,
    BrandingSettingsUpdate,
    GitSettingsUpdate,
    SAMLSettingsUpdate,
    SecuritySettingsUpdate,
    SettingCreate,
    SettingUpdate,
)

AUDIT_SETTINGS_KEYS = frozenset(
    AuditSettingsUpdate.keys(exclude={"audit_webhook_custom_header_patch"})
)
_AUDIT_WEBHOOK_LOCKED_KEYS = frozenset(
    {"audit_webhook_url", "audit_webhook_custom_headers"}
)


def resolve_audit_webhook_header_patch(
    stored: object,
    patch: HeaderPatch,
    *,
    decryption_failed: bool = False,
) -> dict[str, str] | None:
    """Merge a per-header patch into stored audit webhook headers.

    Raises:
        TracecatValidationError: If stored headers could not be decrypted.
    """
    if decryption_failed:
        raise TracecatValidationError(
            "Stored headers cannot be read; replace them with "
            "audit_webhook_custom_headers"
        )
    base = (
        {
            name: value
            for name, value in stored.items()
            if isinstance(name, str) and isinstance(value, str)
        }
        if isinstance(stored, dict)
        else {}
    )
    merged = merge_header_patch(
        base,
        set_headers={
            name: value.get_secret_value() for name, value in patch.set.items()
        },
        remove=patch.remove,
    )
    return merged or None


def _normalize_audit_webhook_url(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def resolve_audit_webhook_header_update(
    params: AuditSettingsUpdate,
    *,
    stored_url: object,
    stored_headers: object,
    headers_decryption_failed: bool = False,
) -> dict[str, Any]:
    """Scope stored audit webhook headers to the saved webhook URL."""
    updates = params.model_dump(
        exclude_unset=True, exclude={"audit_webhook_custom_header_patch"}
    )
    url_submitted = "audit_webhook_url" in params.model_fields_set
    current_url = _normalize_audit_webhook_url(stored_url)
    next_url = (
        _normalize_audit_webhook_url(params.audit_webhook_url)
        if url_submitted
        else current_url
    )
    same_target = not url_submitted or (
        current_url is not None and current_url == next_url
    )
    has_stored_headers = (
        isinstance(stored_headers, dict) and bool(stored_headers)
    ) or headers_decryption_failed

    if params.audit_webhook_custom_header_patch is not None:
        if not same_target and has_stored_headers:
            raise TracecatValidationError(
                "Cannot reuse stored audit webhook headers when changing the URL"
            )
        updates["audit_webhook_custom_headers"] = (
            None
            if url_submitted and next_url is None
            else resolve_audit_webhook_header_patch(
                stored_headers if same_target else None,
                params.audit_webhook_custom_header_patch,
                decryption_failed=headers_decryption_failed if same_target else False,
            )
        )
    elif (url_submitted and next_url is None) or (
        not same_target
        and "audit_webhook_custom_headers" not in params.model_fields_set
    ):
        updates["audit_webhook_custom_headers"] = None

    return updates


class AgentOtelEndpointNotAllowedError(Exception):
    """Raised when the OTel collector endpoint resolves to a non-public address."""


def _deserialize_setting_value(
    setting: OrganizationSetting, *, encryption_key: SecretStr | None = None
) -> Any:
    value_bytes = setting.value
    if setting.is_encrypted:
        encryption_key = encryption_key or SecretStr(get_db_encryption_key())
        value_bytes = decrypt_value(
            value_bytes,
            key=encryption_key.get_secret_value(),
        )
    return orjson.loads(value_bytes)


class SettingsService(BaseOrgService):
    """Service for managing organization settings.

    Requires a role with organization_id (enforced by BaseOrgService).
    """

    service_name = "settings"
    groups: list[type[BaseSettingsGroup]] = [
        AgentSettingsUpdate,
        AgentOtelSettingsUpdate,
        GitSettingsUpdate,
        SAMLSettingsUpdate,
        AppSettingsUpdate,
        AuditSettingsUpdate,
        SecuritySettingsUpdate,
        BrandingSettingsUpdate,
    ]
    """The set of settings groups that are managed by the service."""

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role=role)
        self._encryption_key = SecretStr(get_db_encryption_key())

    def _serialize_value_bytes(self, value: Any) -> bytes:
        return orjson.dumps(
            value, default=to_jsonable_python, option=orjson.OPT_SORT_KEYS
        )

    def _system_keys(self) -> set[str]:
        """The set of keys that are reserved for system settings."""
        return {key for cls in self.groups for key in cls.keys()}

    async def init_default_settings(self) -> None:
        """Insert missing defaults without overwriting settings from concurrent callers."""
        for cls in self.groups:
            persisted_keys = cls.keys()
            for key, value in cls():
                if key not in persisted_keys:
                    continue
                params = SettingCreate(
                    key=key,
                    value=value,
                    is_sensitive=key in SENSITIVE_SETTINGS_KEYS,
                )
                await self.session.execute(
                    pg_insert(OrganizationSetting)
                    .values(
                        organization_id=self.organization_id,
                        key=params.key,
                        value_type=params.value_type,
                        value=self._encode_setting_value(params),
                        is_encrypted=params.is_sensitive,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[
                            OrganizationSetting.organization_id,
                            OrganizationSetting.key,
                        ]
                    )
                )
        await self.session.commit()

    def get_value(self, setting: OrganizationSetting) -> Any:
        return _deserialize_setting_value(
            setting,
            encryption_key=self._encryption_key,
        )

    def get_values_with_decryption_fallback(
        self,
        settings: Sequence[OrganizationSetting],
    ) -> tuple[dict[str, Any], list[str]]:
        """Deserialize settings while tolerating encrypted decrypt failures.

        If an encrypted setting cannot be decrypted, return `None` for that key
        and include the key in `decryption_failed_keys` so callers can prompt for
        reconfiguration instead of failing the entire response.
        """
        values: dict[str, Any] = {}
        decryption_failed_keys: list[str] = []
        for setting in settings:
            try:
                values[setting.key] = self.get_value(setting)
            except (InvalidToken, ValueError) as e:
                if not setting.is_encrypted:
                    raise
                values[setting.key] = None
                decryption_failed_keys.append(setting.key)
                self.logger.warning(
                    "Failed to decrypt org setting; returning null and marking for reconfiguration",
                    key=setting.key,
                    error=str(e),
                )
        return values, decryption_failed_keys

    async def list_org_settings(
        self,
        *,
        keys: Collection[str] | None = None,
        value_type: str | None = None,
        is_encrypted: bool | None = None,
        limit: int | None = None,
        populate_existing: bool = False,
    ) -> Sequence[OrganizationSetting]:
        """List organization settings with optional filters.

        Args:
            keys: Filter settings by a set of specific keys
            value_type: Filter settings by their value type
            is_encrypted: Filter settings by their encryption status
            limit: Maximum number of settings to return
            populate_existing: Refresh already-loaded ORM rows from the database

        Returns:
            Sequence[OrganizationSetting]: List of matching organization settings
        """
        statement = select(OrganizationSetting).where(
            OrganizationSetting.organization_id == self.organization_id
        )

        if keys is not None:
            statement = statement.where(OrganizationSetting.key.in_(keys))
        if value_type is not None:
            statement = statement.where(OrganizationSetting.value_type == value_type)
        if is_encrypted is not None:
            statement = statement.where(
                OrganizationSetting.is_encrypted == is_encrypted
            )

        if limit is not None:
            statement = statement.limit(limit)
        if populate_existing:
            statement = statement.execution_options(populate_existing=True)

        result = await self.session.execute(statement)
        return result.scalars().all()

    async def get_org_setting(
        self, key: str, *, populate_existing: bool = False
    ) -> OrganizationSetting | None:
        """Get the current organization settings.

        Returns:
            Settings: The current organization settings configuration
        """
        statement = select(OrganizationSetting).where(
            OrganizationSetting.organization_id == self.organization_id,
            OrganizationSetting.key == key,
        )
        if populate_existing:
            statement = statement.execution_options(populate_existing=True)
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    def _encode_setting_value(self, params: SettingCreate) -> bytes:
        value_bytes = self._serialize_value_bytes(params.value)
        if params.is_sensitive:
            return encrypt_value(
                value_bytes, key=self._encryption_key.get_secret_value()
            )
        return value_bytes

    async def _create_org_setting(self, params: SettingCreate) -> OrganizationSetting:
        """Create a new organization setting."""
        setting = OrganizationSetting(
            organization_id=self.organization_id,
            key=params.key,
            value_type=params.value_type,
            value=self._encode_setting_value(params),
            is_encrypted=params.is_sensitive,
        )
        self.session.add(setting)
        return setting

    async def _commit_settings(self) -> None:
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(
                exc, "uq_organization_settings_organization_id_key"
            ):
                raise
            raise TracecatConflictError("Setting already exists") from exc

    async def _clear_stored_audit_webhook_headers(self) -> None:
        """Clear saved audit webhook headers in the current transaction."""
        if headers_setting := await self.get_org_setting(
            "audit_webhook_custom_headers", populate_existing=True
        ):
            await self._update_setting(headers_setting, SettingUpdate(value=None))

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="create")
    async def create_org_setting(self, params: SettingCreate) -> OrganizationSetting:
        """Create a new organization setting."""
        if params.key in _AUDIT_WEBHOOK_LOCKED_KEYS:
            await lock_audit_webhook_settings(self.session, self.organization_id)
            if params.key == "audit_webhook_url":
                await self._clear_stored_audit_webhook_headers()
        setting = await self._create_org_setting(params)
        await self._commit_settings()
        if params.key in AUDIT_SETTINGS_KEYS:
            clear_audit_setting_cache(
                sink="organization", organization_id=self.organization_id
            )
        return setting

    async def _update_setting(
        self, setting: OrganizationSetting, params: SettingUpdate
    ) -> OrganizationSetting:
        """Update a single organization setting but don't commit."""
        set_fields = params.model_dump(exclude_unset=True)

        # Handle value updates
        if "value" in set_fields:
            value_bytes = self._serialize_value_bytes(set_fields["value"])

            # Use existing encryption status
            if setting.is_encrypted:
                setting.value = encrypt_value(
                    value_bytes, key=self._encryption_key.get_secret_value()
                )
            else:
                setting.value = value_bytes

            set_fields.pop("value")

        # Update any remaining fields (only value_type at this point)
        for field, value in set_fields.items():
            setattr(setting, field, value)
        return setting

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_org_setting(
        self, setting: OrganizationSetting, params: SettingUpdate
    ) -> OrganizationSetting:
        """Update the organization settings.

        Args:
            setting (OrganizationSetting): The existing setting to update
            params (SettingUpdate): The new setting parameters to apply

        Returns:
            OrganizationSetting: The updated settings configuration
        """
        if setting.key in _AUDIT_WEBHOOK_LOCKED_KEYS:
            await lock_audit_webhook_settings(self.session, self.organization_id)
            await self.session.refresh(setting)
            if (
                setting.key == "audit_webhook_url"
                and "value" in params.model_fields_set
            ):
                stored_values, _ = self.get_values_with_decryption_fallback([setting])
                current_url = _normalize_audit_webhook_url(
                    stored_values.get("audit_webhook_url")
                )
                next_url = _normalize_audit_webhook_url(params.value)
                if current_url is None or current_url != next_url:
                    await self._clear_stored_audit_webhook_headers()
        updated_setting = await self._update_setting(setting, params)
        self.session.add(updated_setting)
        await self.session.commit()
        if setting.key in AUDIT_SETTINGS_KEYS:
            clear_audit_setting_cache(
                sink="organization", organization_id=self.organization_id
            )
        await self.session.refresh(updated_setting)
        return updated_setting

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="delete")
    async def delete_org_setting(self, setting: OrganizationSetting) -> None:
        """Delete an organization setting."""
        if setting.key in self._system_keys():
            self.logger.warning(
                "Cannot delete system setting", key=setting.key, setting=setting
            )
            return
        await self.session.delete(setting)
        await self.session.commit()
        if setting.key in AUDIT_SETTINGS_KEYS:
            clear_audit_setting_cache(
                sink="organization", organization_id=self.organization_id
            )

    # Grouped settings

    async def _update_grouped_settings(
        self, settings: Sequence[OrganizationSetting], params: BaseModel
    ) -> None:
        updated_fields = params.model_dump(exclude_unset=True)
        settings_by_key = {setting.key: setting for setting in settings}
        for key, value in updated_fields.items():
            setting = settings_by_key.get(key)
            if setting is None:
                setting = await self._create_org_setting(
                    SettingCreate(
                        key=key,
                        value=value,
                        is_sensitive=key in SENSITIVE_SETTINGS_KEYS,
                    )
                )
                settings_by_key[key] = setting
            else:
                params = SettingUpdate(value=value)
                await self._update_setting(setting, params)
        await self._commit_settings()

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_git_settings(self, params: GitSettingsUpdate) -> None:
        self.logger.info(f"Updating Git settings: {params}")
        # Ignore read-only fields
        git_settings = await self.list_org_settings(keys=GitSettingsUpdate.keys())
        await self._update_grouped_settings(git_settings, params)

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_saml_settings(self, params: SAMLSettingsUpdate) -> None:
        saml_settings = await self.list_org_settings(keys=SAMLSettingsUpdate.keys())
        await self._update_grouped_settings(saml_settings, params)

    @require_scope("org:settings:update")
    async def get_stored_audit_webhook_secrets(
        self,
    ) -> tuple[str | None, dict[str, str] | None, bool, dict[str, Any] | None]:
        """Return stored webhook URL, decrypted headers, decrypt status, and custom payload."""
        settings = await self.list_org_settings(
            keys={
                "audit_webhook_url",
                "audit_webhook_custom_headers",
                "audit_webhook_custom_payload",
            }
        )
        values, failed = self.get_values_with_decryption_fallback(settings)
        raw_url = values.get("audit_webhook_url")
        stored_url = raw_url.strip() if isinstance(raw_url, str) else None
        raw_headers = values.get("audit_webhook_custom_headers")
        headers = (
            {
                name: value
                for name, value in raw_headers.items()
                if isinstance(name, str) and isinstance(value, str)
            }
            if isinstance(raw_headers, dict)
            else None
        )
        raw_payload = values.get("audit_webhook_custom_payload")
        payload = raw_payload if isinstance(raw_payload, dict) else None
        return stored_url, headers, "audit_webhook_custom_headers" in failed, payload

    @require_scope("org:settings:update")
    async def get_stored_audit_webhook_headers(
        self,
    ) -> tuple[dict[str, str] | None, bool]:
        """Return decrypted audit webhook headers and whether decryption failed."""
        _, headers, failed, _ = await self.get_stored_audit_webhook_secrets()
        return headers, failed

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="read")
    async def reveal_audit_webhook_custom_payload(self) -> dict[str, Any] | None:
        """Return decrypted audit webhook custom payload on explicit reveal."""
        _, _, _, payload = await self.get_stored_audit_webhook_secrets()
        return payload

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_audit_settings(self, params: AuditSettingsUpdate) -> None:
        await lock_audit_webhook_settings(self.session, self.organization_id)
        audit_settings = await self.list_org_settings(
            keys=AUDIT_SETTINGS_KEYS, populate_existing=True
        )
        values, failed = self.get_values_with_decryption_fallback(
            [s for s in audit_settings if s.key in _AUDIT_WEBHOOK_LOCKED_KEYS]
        )
        try:
            update_data = resolve_audit_webhook_header_update(
                params,
                stored_url=values.get("audit_webhook_url"),
                stored_headers=values.get("audit_webhook_custom_headers"),
                headers_decryption_failed="audit_webhook_custom_headers" in failed,
            )
        except TracecatValidationError:
            await self.session.rollback()
            raise
        resolved = AuditSettingsUpdate.model_validate(update_data)
        await self._update_grouped_settings(audit_settings, resolved)
        clear_audit_setting_cache(
            sink="organization", organization_id=self.organization_id
        )

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_security_settings(self, params: SecuritySettingsUpdate) -> None:
        """Persist the organization IP allowlist.

        Callers must clear the allowlist cache after this commits; the service
        cannot import the enforcement module without creating an import cycle.
        """
        security_settings = await self.list_org_settings(
            keys=SecuritySettingsUpdate.keys()
        )
        await self._update_grouped_settings(security_settings, params)

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_app_settings(self, params: AppSettingsUpdate) -> None:
        app_settings = await self.list_org_settings(keys=AppSettingsUpdate.keys())
        await self._update_grouped_settings(app_settings, params)

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_branding_settings(self, params: BrandingSettingsUpdate) -> None:
        branding_settings = await self.list_org_settings(
            keys=BrandingSettingsUpdate.keys()
        )
        await self._update_grouped_settings(branding_settings, params)

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_agent_settings(self, params: AgentSettingsUpdate) -> None:
        agent_settings = await self.list_org_settings(keys=AgentSettingsUpdate.keys())
        await self._update_grouped_settings(agent_settings, params)

    @require_scope("org:settings:update")
    @audit_log(resource_type="organization_setting", action="update")
    async def update_agent_otel_settings(self, params: AgentOtelSettingsUpdate) -> None:
        otel_config = params.agent_otel_config
        if otel_config.enabled and otel_config.endpoint is not None:
            # The host posts tenant telemetry to this endpoint, so a private
            # address would make it an internal-network oracle. Reject before
            # persisting; the error carries no address.
            try:
                await validate_url_resolves_public_async(str(otel_config.endpoint))
            except DisallowedUrlError as exc:
                raise AgentOtelEndpointNotAllowedError from exc

        otel_settings = await self.list_org_settings(
            keys=AgentOtelSettingsUpdate.keys()
        )
        await self._update_grouped_settings(otel_settings, params)


def _resolve_setting_override(key: str) -> Any:
    if override_val := get_setting_override(key):
        logger.warning(
            "Using environment override for setting. "
            "This is not recommended for production environments.",
            key=key,
            override=override_val,
        )
        match override_val.lower():
            case "true" | "1":
                return True
            case "false" | "0":
                return False
            case _:
                return override_val
    return UNSET


async def get_setting_from_bypass_session(
    key: str,
    *,
    organization_id: OrganizationID,
    session: SupportsExecute,
    default: Any = UNSET,
) -> Any | None:
    """Read an org setting through a caller-owned RLS-bypass session.

    This helper neither changes RLS context nor acquires a database connection.
    Callers must supply an already-authorized bypass session and an explicit
    organization ID.
    """
    override = _resolve_setting_override(key)
    if override is not UNSET:
        return override

    statement = select(OrganizationSetting).where(
        OrganizationSetting.organization_id == organization_id,
        OrganizationSetting.key == key,
    )
    result = await session.execute(statement)
    setting = result.scalar_one_or_none()
    no_default_val = _deserialize_setting_value(setting) if setting else None

    if no_default_val is None and default is not UNSET:
        logger.debug("Setting not found, using default value", key=key)
        return default
    return no_default_val


async def get_settings_from_bypass_session(
    keys: Sequence[str],
    *,
    organization_id: OrganizationID,
    session: SupportsExecute,
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Read multiple org settings in one query through a caller-owned bypass session."""
    values: dict[str, Any] = {}
    missing_keys: list[str] = []
    for key in keys:
        override = _resolve_setting_override(key)
        if override is not UNSET:
            values[key] = override
        else:
            missing_keys.append(key)

    if missing_keys:
        statement = select(OrganizationSetting).where(
            OrganizationSetting.organization_id == organization_id,
            OrganizationSetting.key.in_(missing_keys),
        )
        result = await session.execute(statement)
        rows = {setting.key: setting for setting in result.scalars().all()}
        for key in missing_keys:
            setting = rows.get(key)
            val = _deserialize_setting_value(setting) if setting else None
            if val is None and defaults is not None and key in defaults:
                logger.debug("Setting not found, using default value", key=key)
                values[key] = defaults[key]
            else:
                values[key] = val

    return values


async def any_user_org_setting_true(
    key: str,
    *,
    user_id: uuid.UUID,
    session: SupportsExecute,
) -> bool:
    """Return whether ``key`` evaluates to True in any org ``user_id`` belongs to.

    Uses a single query through a caller-owned RLS-bypass session instead of
    loading each organization's setting one at a time.
    """
    override = _resolve_setting_override(key)
    if override is not UNSET:
        if override is not True:
            return False
        has_membership = await session.execute(
            select(exists().where(OrganizationMembership.user_id == user_id))
        )
        return bool(has_membership.scalar())

    statement = (
        select(OrganizationSetting)
        .join(
            OrganizationMembership,
            OrganizationMembership.organization_id
            == OrganizationSetting.organization_id,
        )
        .where(
            OrganizationMembership.user_id == user_id,
            OrganizationSetting.key == key,
        )
    )
    result = await session.execute(statement)
    return any(
        _deserialize_setting_value(row) is True for row in result.scalars().all()
    )


async def workspace_allows_error_details(
    *,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID,
    session: SupportsExecute,
) -> bool:
    """Whether the org lets this workspace's actions opt out of secret error withholding.

    Fails closed: any lookup failure or malformed value denies the workspace.
    """
    try:
        value = await get_setting_from_bypass_session(
            "app_unsafe_disable_secret_error_withholding_workspace_ids",
            organization_id=organization_id,
            session=session,
            default=[],
        )
    except SQLAlchemyError as e:
        logger.warning(
            "Failed to read error-details workspace allow-list; denying",
            organization_id=organization_id,
            workspace_id=workspace_id,
            error=str(e),
        )
        return False
    if not isinstance(value, list):
        return False
    return str(workspace_id) in {str(item) for item in value}


async def get_setting(
    key: str,
    *,
    role: Role | None = None,
    session: AsyncSession | None = None,
    default: Any = UNSET,
) -> Any | None:
    """Shorthand to get a setting value from the database."""
    role = role or ctx_role.get()

    # If no role is available, return default or None
    if role is None:
        return default if default is not UNSET else None

    override = _resolve_setting_override(key)
    if override is not UNSET:
        return override

    # If role has no organization_id, fetch the default org
    if role is not None and role.organization_id is None:
        if session:
            default_org_id = await get_default_organization_id(session)
        else:
            async with get_async_session_bypass_rls_context_manager() as sess:
                default_org_id = await get_default_organization_id(sess)

        # If no default organization is available, return default
        if default_org_id is None:
            logger.debug(
                "No organization available for setting lookup, using default",
                key=key,
            )
            return default if default is not UNSET else None

        # Preserve all existing role attributes while binding org scope.
        role = role.model_copy(update={"organization_id": default_org_id})

    if session:
        await set_rls_context_from_role(session, role)
        service = SettingsService(session=session, role=role)
        setting = await service.get_org_setting(key)
        no_default_val = service.get_value(setting) if setting else None

    else:
        async with SettingsService.with_session(role=role) as service:
            setting = await service.get_org_setting(key)
            no_default_val = service.get_value(setting) if setting else None

    if no_default_val is None and default is not UNSET:
        logger.debug("Setting not found, using default value", key=key)
        return default
    return no_default_val


async def get_setting_cached(
    key: str,
    *,
    default: Any | None = None,
) -> Any | None:
    """Cached version of get_setting function.

    Cache is keyed by (key, organization_id) to prevent cross-tenant data leakage.
    Uses context role and session - use get_setting() for explicit role/session control.

    Args:
        key: The setting key to retrieve
        default: Optional default value if setting not found. Must be hashable.

    Returns:
        The setting value or None if not found
    """
    # Resolve organization_id from context for cache key
    role = ctx_role.get()
    organization_id = role.organization_id if role else None

    return await _get_setting_cached_by_org(key, organization_id, default)


@alru_cache(ttl=30)
async def _get_setting_cached_by_org(
    key: str,
    organization_id: OrganizationID | None,
    default: Any | None = None,
) -> Any | None:
    """Internal cached implementation keyed by (key, organization_id).

    This ensures different organizations have isolated cache entries.
    """
    logger.debug("Cache miss", key=key, organization_id=organization_id)
    role = ctx_role.get()
    sess = ctx_session.get(None)
    return await get_setting(key, role=role, session=sess, default=default)


def get_setting_override(key: str) -> Any | None:
    """Get an environment override for a setting."""
    # Only allow overrides for specific settings
    allowed_override_keys = {
        "saml_enabled",
    }

    if key not in allowed_override_keys:
        logger.debug(f"Setting override not supported: {key}")
        return None

    return os.environ.get(f"TRACECAT__SETTING_OVERRIDE_{key.upper()}")
