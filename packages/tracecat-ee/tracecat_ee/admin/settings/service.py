"""Platform settings service."""

from __future__ import annotations

from typing import Any

import orjson
from cryptography.fernet import InvalidToken
from pydantic import SecretStr
from pydantic_core import to_jsonable_python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.audit.logger import audit_log
from tracecat.audit.service import clear_audit_setting_cache
from tracecat.auth.ip_allowlist import (
    PLATFORM_ADMIN_IP_ALLOWLIST_ENABLED_KEY,
    PLATFORM_ADMIN_IP_ALLOWLISTS_KEY,
)
from tracecat.auth.mfa.constants import PLATFORM_ADMIN_MFA_REQUIRED_KEY
from tracecat.auth.mfa.policy import ensure_can_enable_mfa_policy
from tracecat.auth.mfa.schemas import MfaPolicyRead, MfaPolicyUpdate
from tracecat.auth.mfa.webauthn import webauthn_unavailable_reason
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import PlatformRole
from tracecat.db.locks import lock_audit_webhook_settings
from tracecat.db.models import PlatformSetting
from tracecat.exceptions import TracecatValidationError
from tracecat.headers import header_names_from_mapping
from tracecat.secrets.encryption import decrypt_value, encrypt_value
from tracecat.service import BasePlatformService
from tracecat.settings.schemas import (
    AuditSettingsUpdate,
    parse_stored_ip_allowlists,
    payload_keys_from_mapping,
)
from tracecat.settings.service import resolve_audit_webhook_header_update
from tracecat_ee.admin.settings.schemas import (
    PlatformAuditSettingsRead,
    PlatformAuditSettingsUpdate,
    PlatformRegistrySettingsRead,
    PlatformRegistrySettingsUpdate,
    PlatformSecuritySettingsRead,
    PlatformSecuritySettingsUpdate,
)

# Platform settings keys that should be encrypted
SENSITIVE_PLATFORM_KEYS: set[str] = {
    "audit_webhook_url",
    "audit_webhook_custom_headers",
    "audit_webhook_custom_payload",
}

# Registry-related platform settings
REGISTRY_SETTINGS_KEYS = {
    "git_repo_url",
    "git_repo_package_name",
    "git_allowed_domains",
}

AUDIT_SETTINGS_KEYS = AuditSettingsUpdate.keys()

SECURITY_SETTINGS_KEYS = {
    PLATFORM_ADMIN_IP_ALLOWLIST_ENABLED_KEY,
    PLATFORM_ADMIN_IP_ALLOWLISTS_KEY,
}


class AdminSettingsService(BasePlatformService):
    """Platform-level settings management."""

    service_name = "admin_settings"

    def __init__(self, session: AsyncSession, role: PlatformRole):
        super().__init__(session, role)
        self._encryption_key = SecretStr(get_db_encryption_key())

    def _serialize_value(self, value: Any) -> bytes:
        return orjson.dumps(
            value, default=to_jsonable_python, option=orjson.OPT_SORT_KEYS
        )

    def _deserialize_value(self, value: bytes) -> Any:
        return orjson.loads(value)

    def _get_value(self, setting: PlatformSetting) -> Any:
        value_bytes = setting.value
        if setting.is_encrypted:
            value_bytes = decrypt_value(
                value_bytes, key=self._encryption_key.get_secret_value()
            )
        return self._deserialize_value(value_bytes)

    async def _get_settings(self, keys: set[str]) -> dict[str, Any]:
        """Get multiple platform settings."""
        stmt = select(PlatformSetting).where(PlatformSetting.key.in_(keys))
        result = await self.session.execute(stmt)
        return {s.key: self._get_value(s) for s in result.scalars().all()}

    async def _get_settings_with_decryption_fallback(
        self, keys: set[str], *, populate_existing: bool = False
    ) -> tuple[dict[str, Any], list[str]]:
        """Get platform settings while tolerating encrypted decrypt failures."""
        stmt = select(PlatformSetting).where(PlatformSetting.key.in_(keys))
        if populate_existing:
            stmt = stmt.execution_options(populate_existing=True)
        result = await self.session.execute(stmt)
        values: dict[str, Any] = {}
        decryption_failed_keys: list[str] = []
        for setting in result.scalars().all():
            try:
                values[setting.key] = self._get_value(setting)
            except (InvalidToken, ValueError) as exc:
                if not setting.is_encrypted:
                    raise
                values[setting.key] = None
                decryption_failed_keys.append(setting.key)
                self.logger.warning(
                    "Failed to decrypt platform setting; returning null and marking for reconfiguration",
                    key=setting.key,
                    error=str(exc),
                )
        return values, decryption_failed_keys

    async def _upsert_setting(
        self, key: str, value: Any, *, populate_existing: bool = False
    ) -> None:
        """Create or update a platform setting."""
        stmt = select(PlatformSetting).where(PlatformSetting.key == key)
        if populate_existing:
            stmt = stmt.execution_options(populate_existing=True)
        result = await self.session.execute(stmt)
        setting = result.scalar_one_or_none()

        is_sensitive = key in SENSITIVE_PLATFORM_KEYS
        value_bytes = self._serialize_value(value)
        if is_sensitive:
            value_bytes = encrypt_value(
                value_bytes, key=self._encryption_key.get_secret_value()
            )

        if setting:
            setting.value = value_bytes
            setting.is_encrypted = is_sensitive
        else:
            setting = PlatformSetting(
                key=key,
                value=value_bytes,
                value_type="json",
                is_encrypted=is_sensitive,
            )
            self.session.add(setting)

    async def get_stored_audit_webhook_secrets(
        self,
    ) -> tuple[str | None, dict[str, str] | None, bool, dict[str, Any] | None]:
        """Return stored webhook URL, decrypted headers, status, and custom payload."""
        settings, failed = await self._get_settings_with_decryption_fallback(
            {
                "audit_webhook_url",
                "audit_webhook_custom_headers",
                "audit_webhook_custom_payload",
            }
        )
        raw_url = settings.get("audit_webhook_url")
        stored_url = raw_url.strip() if isinstance(raw_url, str) else None
        raw_headers = settings.get("audit_webhook_custom_headers")
        headers = (
            {
                name: value
                for name, value in raw_headers.items()
                if isinstance(name, str) and isinstance(value, str)
            }
            if isinstance(raw_headers, dict)
            else None
        )
        raw_payload = settings.get("audit_webhook_custom_payload")
        payload = raw_payload if isinstance(raw_payload, dict) else None
        return stored_url, headers, "audit_webhook_custom_headers" in failed, payload

    async def get_stored_audit_webhook_headers(
        self,
    ) -> tuple[dict[str, str] | None, bool]:
        """Return decrypted platform audit webhook headers and decryption status."""
        _, headers, failed, _ = await self.get_stored_audit_webhook_secrets()
        return headers, failed

    async def get_audit_settings(self) -> PlatformAuditSettingsRead:
        """Get platform audit settings."""
        (
            settings,
            decryption_failed_keys,
        ) = await self._get_settings_with_decryption_fallback(AUDIT_SETTINGS_KEYS)
        return PlatformAuditSettingsRead(
            audit_webhook_url=settings.get("audit_webhook_url"),
            audit_webhook_custom_header_names=header_names_from_mapping(
                settings.get("audit_webhook_custom_headers")
            ),
            audit_webhook_custom_payload_keys=payload_keys_from_mapping(
                settings.get("audit_webhook_custom_payload")
            ),
            audit_webhook_payload_attribute=settings.get(
                "audit_webhook_payload_attribute"
            ),
            audit_webhook_verify_ssl=settings.get("audit_webhook_verify_ssl", True),
            decryption_failed_keys=decryption_failed_keys,
        )

    @audit_log(resource_type="platform_setting", action="update")
    async def update_audit_settings(
        self, params: PlatformAuditSettingsUpdate
    ) -> PlatformAuditSettingsRead:
        """Update platform audit settings."""
        await lock_audit_webhook_settings(self.session, None)
        stored, failed = await self._get_settings_with_decryption_fallback(
            {"audit_webhook_url", "audit_webhook_custom_headers"},
            populate_existing=True,
        )
        try:
            updates = resolve_audit_webhook_header_update(
                params,
                stored_url=stored.get("audit_webhook_url"),
                stored_headers=stored.get("audit_webhook_custom_headers"),
                headers_decryption_failed="audit_webhook_custom_headers" in failed,
            )
        except TracecatValidationError:
            await self.session.rollback()
            raise
        for key, value in updates.items():
            await self._upsert_setting(key, value, populate_existing=True)
        await self.session.commit()
        clear_audit_setting_cache(sink="platform")
        return await self.get_audit_settings()

    async def get_registry_settings(self) -> PlatformRegistrySettingsRead:
        """Get platform registry settings."""
        settings = await self._get_settings(REGISTRY_SETTINGS_KEYS)
        return PlatformRegistrySettingsRead(
            git_repo_url=settings.get("git_repo_url"),
            git_repo_package_name=settings.get("git_repo_package_name"),
            git_allowed_domains=settings.get("git_allowed_domains"),
        )

    @audit_log(resource_type="platform_setting", action="update")
    async def update_registry_settings(
        self, params: PlatformRegistrySettingsUpdate
    ) -> PlatformRegistrySettingsRead:
        """Update platform registry settings."""
        for key, value in params.model_dump(exclude_unset=True).items():
            if value is not None:
                # Convert set to list for JSON serialization
                if isinstance(value, set):
                    value = list(value)
                await self._upsert_setting(key, value)
        await self.session.commit()
        return await self.get_registry_settings()

    async def get_security_settings(self) -> PlatformSecuritySettingsRead:
        """Get the platform admin IP allowlist."""
        settings = await self._get_settings(SECURITY_SETTINGS_KEYS)
        return PlatformSecuritySettingsRead(
            ip_allowlist_enabled=settings.get(PLATFORM_ADMIN_IP_ALLOWLIST_ENABLED_KEY)
            is True,
            ip_allowlists=parse_stored_ip_allowlists(
                settings.get(PLATFORM_ADMIN_IP_ALLOWLISTS_KEY)
            ),
        )

    @audit_log(resource_type="platform_setting", action="update")
    async def update_security_settings(
        self, params: PlatformSecuritySettingsUpdate
    ) -> PlatformSecuritySettingsRead:
        """Replace the platform admin IP allowlist.

        Callers must clear the IP allowlist cache after this commits.
        """
        await self._upsert_setting(
            PLATFORM_ADMIN_IP_ALLOWLIST_ENABLED_KEY, params.ip_allowlist_enabled
        )
        await self._upsert_setting(
            PLATFORM_ADMIN_IP_ALLOWLISTS_KEY,
            [allowlist.model_dump(mode="json") for allowlist in params.ip_allowlists],
        )
        await self.session.commit()
        return await self.get_security_settings()

    async def get_mfa_settings(self) -> MfaPolicyRead:
        """Whether platform admins must sign in with a security key."""
        settings = await self._get_settings({PLATFORM_ADMIN_MFA_REQUIRED_KEY})
        reason = webauthn_unavailable_reason()
        return MfaPolicyRead(
            mfa_required=settings.get(PLATFORM_ADMIN_MFA_REQUIRED_KEY) is True,
            webauthn_available=reason is None,
            webauthn_unavailable_reason=reason,
        )

    @audit_log(resource_type="platform_setting", action="update")
    async def update_mfa_settings(self, params: MfaPolicyUpdate) -> MfaPolicyRead:
        """Callers must clear the MFA policy cache after this commits."""
        if params.mfa_required:
            if self.role.user_id is None:
                raise TracecatValidationError("A user is required to enable this")
            await ensure_can_enable_mfa_policy(self.session, self.role.user_id)
        await self._upsert_setting(PLATFORM_ADMIN_MFA_REQUIRED_KEY, params.mfa_required)
        await self.session.commit()
        return await self.get_mfa_settings()
