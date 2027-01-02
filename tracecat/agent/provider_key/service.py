"""Service for named LLM provider keys and their preset and workspace bindings."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from typing import Literal, cast
from uuid import UUID

import orjson
import sqlalchemy as sa
from cryptography.fernet import InvalidToken
from pydantic import SecretStr, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError

from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS
from tracecat.agent.exceptions import (
    ProviderFederationSettingsError,
    ProviderKeyAlreadyBoundError,
    ProviderKeyAuthMethodMismatchError,
    ProviderKeyCheckError,
    ProviderKeyCheckErrorCode,
    ProviderKeyNameTakenError,
)
from tracecat.agent.federation.credentials import (
    FEDERATED_PROVIDERS,
    prepare_credentials_for_save,
    stored_auth_method,
)
from tracecat.agent.federation.issuer import build_subject, get_issuer_url
from tracecat.agent.gateway_providers import CUSTOM_MODEL_PROVIDER_SLUG
from tracecat.agent.provider.service import check_provider_key
from tracecat.agent.provider_key.enums import ProviderKeyAuthMethod
from tracecat.agent.provider_key.schemas import (
    AgentProviderKeyBindingCreate,
    AgentProviderKeyBindingRead,
    AgentProviderKeyBindingUpdate,
    AgentProviderKeyCreate,
    AgentProviderKeyRead,
    AgentProviderKeyUpdate,
    AgentProviderKeyWorkloadIdentityRead,
)
from tracecat.agent.provider_key.types import BoundKeys
from tracecat.agent.schemas import ProviderAuthMethod
from tracecat.audit.logger import AuditEventDetails, audit_log
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.authz.controls import require_scope
from tracecat.db.errors import is_foreign_key_violation, is_unique_violation
from tracecat.db.models import (
    AgentPreset,
    AgentProviderKey,
    AgentProviderKeyBinding,
    Workspace,
)
from tracecat.db.rls import is_rls_mode_enforce, set_rls_context_from_role
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.logger import logger
from tracecat.pagination import Page, PageParams, paginate
from tracecat.secrets.encryption import decrypt_keyvalues, encrypt_keyvalues
from tracecat.secrets.schemas import SecretKeyValue
from tracecat.service import BaseOrgService

_KEY_NAME_CONSTRAINT = "uq_agent_provider_key_organization_id_provider_name"
_BINDING_PRESET_CONSTRAINT = "uq_agent_provider_key_binding_preset_id_provider"
_BINDING_WORKSPACE_CONSTRAINT = "uq_agent_provider_key_binding_workspace_id_provider"
_BINDING_REFERENCE_CONSTRAINTS = (
    "fk_agent_provider_key_binding_key",
    "fk_agent_provider_key_binding_preset",
    "fk_agent_provider_key_binding_workspace_id_workspace",
)
# Decrypting stored values raises these for bad ciphertext, JSON or shape, and
# the mismatch error when they disagree with the key's auth method.
UNDECRYPTABLE_ERRORS = (
    InvalidToken,
    orjson.JSONDecodeError,
    ValidationError,
    ProviderKeyAuthMethodMismatchError,
)


def _validate_key_provider(provider: str) -> None:
    if provider == CUSTOM_MODEL_PROVIDER_SLUG:
        raise TracecatValidationError(
            "Custom model providers are configured per model in the catalog, "
            "not as provider keys."
        )


def _validate_credentials(provider: str, credentials: Mapping[str, str]) -> None:
    """Check credential keys against the provider's credential fields."""
    _validate_key_provider(provider)
    if (config := PROVIDER_CREDENTIAL_CONFIGS.get(provider)) is None:
        raise TracecatValidationError(f"Unknown provider {provider!r}")
    if unknown := sorted(credentials.keys() - {f.key for f in config.fields}):
        raise TracecatValidationError(
            f"Unknown credential fields for {provider}: {', '.join(unknown)}"
        )
    required = {f.key for f in config.fields if f.required}
    if missing := sorted(required - {k for k, v in credentials.items() if v}):
        raise TracecatValidationError(
            f"Missing required credential fields for {provider}: {', '.join(missing)}"
        )


_PROVIDER_AUTH_METHOD = TypeAdapter[ProviderAuthMethod](ProviderAuthMethod)


def _provider_auth_method(auth_method: ProviderKeyAuthMethod) -> ProviderAuthMethod:
    """Return the organization credentials' auth method with the same value."""
    # The ORM loads the column as a plain str.
    return _PROVIDER_AUTH_METHOD.validate_python(str(auth_method))


async def _prepare_credentials(
    provider: str, auth_method: ProviderKeyAuthMethod, credentials: Mapping[str, str]
) -> dict[str, str]:
    """Keep the auth method's fields, validated as organization credentials are.

    An API key is checked with the provider; workload identity settings are not.

    Raises:
        TracecatValidationError: A field is unknown or missing.
        ProviderKeyCheckError: The settings are invalid for the auth method, or
            the provider rejects the API key.
    """
    _validate_credentials(provider, credentials)
    try:
        prepared = prepare_credentials_for_save(
            provider,
            _provider_auth_method(auth_method),
            credentials,
            submitted=credentials,
        )
    except ProviderFederationSettingsError as e:
        raise ProviderKeyCheckError(
            str(e), code=ProviderKeyCheckErrorCode.FEDERATION_INVALID, field=e.field
        ) from e
    if auth_method == ProviderKeyAuthMethod.API_KEY:
        await check_provider_key(provider, prepared)
    return prepared


def _credential_values(credentials: Mapping[str, SecretStr]) -> dict[str, str]:
    return {key: value.get_secret_value() for key, value in credentials.items()}


def _encrypt_credentials(credentials: Mapping[str, str]) -> bytes:
    return encrypt_keyvalues(
        [SecretKeyValue(key=k, value=SecretStr(v)) for k, v in credentials.items()],
        key=get_db_encryption_key(),
    )


def decrypt_provider_key_values(key: AgentProviderKey) -> dict[str, str]:
    """Decrypt a key's values, which must agree with its ``auth_method`` column.

    Raises one of ``UNDECRYPTABLE_ERRORS``.
    """
    keyvalues = decrypt_keyvalues(key.encrypted_keys, key=get_db_encryption_key())
    values = {kv.key: kv.value.get_secret_value() for kv in keyvalues}
    stored = stored_auth_method(key.provider, values) or "api_key"
    if stored != _provider_auth_method(key.auth_method):
        raise ProviderKeyAuthMethodMismatchError(
            f"Provider key {key.id} is {key.auth_method} but its values are {stored}"
        )
    return values


def _key_read(key: AgentProviderKey) -> AgentProviderKeyRead:
    try:
        credential_keys = sorted(decrypt_provider_key_values(key))
        is_corrupted = False
    except UNDECRYPTABLE_ERRORS as e:
        credential_keys = []
        is_corrupted = True
        logger.warning(
            "Failed to decrypt provider key values; returning key without fields",
            key_id=str(key.id),
            error_type=type(e).__name__,
        )
    # A key whose provider stopped federating must not break listing its org's keys.
    spec = FEDERATED_PROVIDERS.get(key.provider)
    workload_identity = (
        AgentProviderKeyWorkloadIdentityRead(
            issuer_url=get_issuer_url(),
            subject=build_subject(key.organization_id),
            audience=spec.audience,
        )
        if key.auth_method == ProviderKeyAuthMethod.WORKLOAD_IDENTITY
        and spec is not None
        else None
    )
    return AgentProviderKeyRead(
        id=key.id,
        provider=key.provider,
        name=key.name,
        auth_method=key.auth_method,
        credential_keys=credential_keys,
        is_corrupted=is_corrupted,
        workload_identity=workload_identity,
        created_at=key.created_at,
        updated_at=key.updated_at,
    )


def _merge_credentials(
    key: AgentProviderKey, given: Mapping[str, str]
) -> dict[str, str]:
    """Return ``given`` with each blank value replaced by the key's stored value.

    Raises:
        TracecatValidationError: A value is blank and the stored values cannot be decrypted.
    """
    stored: dict[str, str] = {}
    try:
        stored = decrypt_provider_key_values(key)
    except UNDECRYPTABLE_ERRORS as e:
        # Undecryptable values can be replaced only when every value is given.
        if any(not value for value in given.values()):
            message = "Stored provider key values cannot be decrypted. Re-enter every value to replace them."
            raise TracecatValidationError(message) from e
        logger.warning(
            "Failed to decrypt provider key values; replacing them in full",
            key_id=str(key.id),
            error_type=type(e).__name__,
        )
    return {
        name: stored[name] if not value and name in stored else value
        for name, value in given.items()
    }


class AgentProviderKeyService(BaseOrgService):
    """Manage an organization's named provider keys and where they are bound."""

    service_name = "agent_provider_key"

    async def _get_key(
        self, key_id: UUID, *, lock: Literal["update", "delete"] | None = None
    ) -> AgentProviderKey:
        statement = sa.select(AgentProviderKey).where(
            AgentProviderKey.organization_id == self.organization_id,
            AgentProviderKey.id == key_id,
        )
        if lock == "update":
            # FOR NO KEY UPDATE: binding inserts take KEY SHARE on this row and must not wait.
            statement = statement.with_for_update(key_share=True).execution_options(
                populate_existing=True
            )
        elif lock == "delete":
            # FOR UPDATE: a concurrent binding insert waits, then fails on the deleted key.
            statement = statement.with_for_update()
        key = await self.session.scalar(statement)
        if key is None:
            raise TracecatNotFoundError(f"Provider key {key_id} not found")
        return key

    async def _flush_key(self, key: AgentProviderKey) -> None:
        """Flush a created or updated key, mapping a duplicate name to a conflict."""
        provider, name = key.provider, key.name
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as e:
            if is_unique_violation(e, _KEY_NAME_CONSTRAINT):
                raise ProviderKeyNameTakenError(
                    f"A {provider} key named {name!r} already exists"
                ) from e
            raise

    @require_scope("agent:read")
    async def list_keys(
        self, page: PageParams, *, provider: str | None = None
    ) -> Page[AgentProviderKeyRead]:
        """List provider keys newest first, without their values."""
        statement = sa.select(AgentProviderKey).where(
            AgentProviderKey.organization_id == self.organization_id
        )
        if provider is not None:
            statement = statement.where(AgentProviderKey.provider == provider)
        return await paginate(
            self.session,
            statement,
            page=page,
            order_by=(AgentProviderKey.created_at.desc(), AgentProviderKey.id.desc()),
            # The statement selects only AgentProviderKey rows.
            row_factory=lambda row: _key_read(cast(AgentProviderKey, row[0])),
        )

    @require_scope("agent:update")
    @audit_log(resource_type="agent_provider_key", action="create")
    async def create_key(self, params: AgentProviderKeyCreate) -> AgentProviderKeyRead:
        """Create a named key; an API key is checked with the provider first."""
        credentials = await _prepare_credentials(
            params.provider, params.auth_method, _credential_values(params.credentials)
        )
        key = AgentProviderKey(
            organization_id=self.organization_id,
            provider=params.provider,
            name=params.name,
            auth_method=params.auth_method,
            encrypted_keys=_encrypt_credentials(credentials),
        )
        self.session.add(key)
        await self._flush_key(key)
        await self.session.refresh(key)
        return _key_read(key)

    @require_scope("agent:update")
    @audit_log(
        resource_type="agent_provider_key", action="update", resource_id_attr="key_id"
    )
    async def update_key(
        self,
        key_id: UUID,
        params: AgentProviderKeyUpdate,
        *,
        expected_auth_method: ProviderKeyAuthMethod | None = None,
    ) -> AgentProviderKeyRead:
        """Rename a key or replace its values in place, keeping its bindings.

        Blank credential values keep the stored value. Switching the auth
        method replaces the values with the new method's. With
        ``expected_auth_method``, a key using another method is rejected.
        """
        key = await self._get_key(key_id, lock="update")
        if expected_auth_method is not None and key.auth_method != expected_auth_method:
            raise TracecatValidationError(
                f"Provider key {key_id} is {key.auth_method}, not {expected_auth_method}."
            )
        if params.name is not None:
            key.name = params.name
        auth_method = ProviderKeyAuthMethod(params.auth_method or key.auth_method)
        if params.credentials is None and auth_method != key.auth_method:
            raise TracecatValidationError(
                "Switching a key's auth method requires its new credentials."
            )
        if params.credentials is not None:
            credentials = await _prepare_credentials(
                key.provider,
                auth_method,
                _merge_credentials(key, _credential_values(params.credentials)),
            )
            key.encrypted_keys = _encrypt_credentials(credentials)
            key.auth_method = auth_method
        await self._flush_key(key)
        await self.session.refresh(key)
        return _key_read(key)

    @require_scope("agent:update")
    @audit_log(
        resource_type="agent_provider_key", action="delete", resource_id_attr="key_id"
    )
    async def delete_key(self, key_id: UUID) -> None:
        """Delete a key; its bindings stay as blocks on the default credentials."""
        key = await self._get_key(key_id, lock="delete")
        await self.session.execute(
            sa.update(AgentProviderKeyBinding)
            .where(
                AgentProviderKeyBinding.organization_id == self.organization_id,
                AgentProviderKeyBinding.key_id == key_id,
            )
            .values(key_id=None)
        )
        await self.session.delete(key)
        await self.session.flush()

    @require_scope("agent:read")
    async def list_bindings(
        self,
        page: PageParams,
        *,
        key_id: UUID | None = None,
        preset_id: UUID | None = None,
        workspace_id: UUID | None = None,
    ) -> Page[AgentProviderKeyBindingRead]:
        """List bindings newest first, optionally for one key or target."""
        statement = sa.select(AgentProviderKeyBinding).where(
            AgentProviderKeyBinding.organization_id == self.organization_id
        )
        if key_id is not None:
            statement = statement.where(AgentProviderKeyBinding.key_id == key_id)
        if preset_id is not None:
            statement = statement.where(AgentProviderKeyBinding.preset_id == preset_id)
        if workspace_id is not None:
            statement = statement.where(
                AgentProviderKeyBinding.workspace_id == workspace_id
            )
        return await paginate(
            self.session,
            statement,
            page=page,
            order_by=(
                AgentProviderKeyBinding.created_at.desc(),
                AgentProviderKeyBinding.id.desc(),
            ),
            row_factory=lambda row: AgentProviderKeyBindingRead.model_validate(row[0]),
        )

    async def _require_workspace(self, workspace_id: UUID) -> None:
        statement = sa.select(Workspace.id).where(
            Workspace.id == workspace_id,
            Workspace.organization_id == self.organization_id,
        )
        if await self.session.scalar(statement) is None:
            raise TracecatNotFoundError(f"Workspace {workspace_id} not found")

    async def _lock_live_preset(self, preset_id: UUID, workspace_id: UUID) -> None:
        """Share-lock the preset, raising unless it is live in the workspace."""
        statement = (
            sa.select(AgentPreset.id)
            .join(Workspace, Workspace.id == AgentPreset.workspace_id)
            .where(
                AgentPreset.id == preset_id,
                AgentPreset.workspace_id == workspace_id,
                AgentPreset.deleted_at.is_(None),
                # The workspace context below checks only the workspace id.
                Workspace.organization_id == self.organization_id,
            )
            .with_for_update(read=True, of=AgentPreset)
        )
        if not is_rls_mode_enforce():
            found = await self.session.scalar(statement)
        else:
            # Presets are visible only inside their workspace under tenant RLS.
            in_workspace = self.role.model_copy(update={"workspace_id": workspace_id})
            await set_rls_context_from_role(self.session, in_workspace)
            try:
                found = await self.session.scalar(statement)
            except Exception:
                # An aborted transaction rejects the restore too; keep the lookup's error.
                with contextlib.suppress(Exception):
                    await set_rls_context_from_role(self.session, self.role)
                raise
            await set_rls_context_from_role(self.session, self.role)
        if found is None:
            raise TracecatNotFoundError(f"Agent preset {preset_id} not found")

    async def _binding_provider(self, params: AgentProviderKeyBindingCreate) -> str:
        """Return the binding's provider: the key's, or the one given without a key."""
        if params.key_id is not None:
            key = await self._get_key(params.key_id)
            if params.provider is not None and params.provider != key.provider:
                raise TracecatValidationError(
                    f"Provider key {key.id} is for {key.provider}, not {params.provider}"
                )
            provider = key.provider
        elif (provider := params.provider) is None:
            raise TracecatValidationError(
                "Give a key to bind, or a provider to block the default credentials for."
            )
        _validate_key_provider(provider)
        if provider not in PROVIDER_CREDENTIAL_CONFIGS:
            raise TracecatValidationError(f"Unknown provider {provider!r}")
        return provider

    @require_scope("agent:update")
    @audit_log(resource_type="agent_provider_key_binding", action="create")
    async def create_binding(
        self, params: AgentProviderKeyBindingCreate
    ) -> AgentProviderKeyBindingRead:
        """Bind a key to a workspace, or to a live preset in that workspace.

        Without a key, block the organization's default credentials for the
        provider there. One binding per provider per target.
        """
        provider = await self._binding_provider(params)
        await self._require_workspace(params.workspace_id)
        if params.preset_id is not None:
            await self._lock_live_preset(params.preset_id, params.workspace_id)
        binding = AgentProviderKeyBinding(
            organization_id=self.organization_id,
            key_id=params.key_id,
            provider=provider,
            preset_id=params.preset_id,
            workspace_id=params.workspace_id,
        )
        target = "preset" if params.preset_id is not None else "workspace"
        try:
            async with self.session.begin_nested():
                self.session.add(binding)
                await self.session.flush()
        except IntegrityError as e:
            if is_unique_violation(
                e, _BINDING_PRESET_CONSTRAINT, _BINDING_WORKSPACE_CONSTRAINT
            ):
                raise ProviderKeyAlreadyBoundError(
                    f"This {target} already has a {provider} binding"
                ) from e
            if is_foreign_key_violation(e, *_BINDING_REFERENCE_CONSTRAINTS):
                raise TracecatNotFoundError(
                    f"The provider key or {target} was deleted"
                ) from e
            raise
        await self.session.refresh(binding)
        return AgentProviderKeyBindingRead.model_validate(binding)

    @require_scope("agent:update")
    @audit_log(
        resource_type="agent_provider_key_binding",
        action="update",
        resource_id_attr="binding_id",
    )
    async def replace_binding_key(
        self, binding_id: UUID, params: AgentProviderKeyBindingUpdate
    ) -> AgentProviderKeyBindingRead:
        """Point a binding at another key for its provider, or at none to block defaults."""
        binding = await self.session.scalar(
            sa.select(AgentProviderKeyBinding)
            .where(
                AgentProviderKeyBinding.organization_id == self.organization_id,
                AgentProviderKeyBinding.id == binding_id,
            )
            .with_for_update()
        )
        if binding is None:
            raise TracecatNotFoundError(f"Provider key binding {binding_id} not found")
        if params.key_id is None:
            binding.key_id = None
        else:
            key = await self._get_key(params.key_id)
            if key.provider != binding.provider:
                raise TracecatValidationError(
                    f"Provider key {key.id} is for {key.provider}, "
                    f"not the binding's {binding.provider}"
                )
            binding.key_id = key.id
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as e:
            if is_foreign_key_violation(e, *_BINDING_REFERENCE_CONSTRAINTS):
                raise TracecatNotFoundError(
                    f"Provider key {params.key_id} was deleted"
                ) from e
            raise
        await self.session.refresh(binding)
        return AgentProviderKeyBindingRead.model_validate(binding)

    @require_scope("agent:update")
    @audit_log(
        resource_type="agent_provider_key_binding",
        action="delete",
        resource_id_attr="binding_id",
    )
    async def delete_binding(self, binding_id: UUID) -> None:
        """Unbind a key from its workspace or preset."""
        binding = await self.session.scalar(
            sa.select(AgentProviderKeyBinding).where(
                AgentProviderKeyBinding.organization_id == self.organization_id,
                AgentProviderKeyBinding.id == binding_id,
            )
        )
        if binding is None:
            raise TracecatNotFoundError(f"Provider key binding {binding_id} not found")
        await self.session.delete(binding)
        await self.session.flush()

    async def _preset_has_bindings(self, preset_id: UUID) -> AuditEventDetails:
        """Audit a preset's binding removal only when it has bindings."""
        bound = await self.session.scalar(
            sa.select(
                sa.exists().where(
                    AgentProviderKeyBinding.organization_id == self.organization_id,
                    AgentProviderKeyBinding.preset_id == preset_id,
                )
            )
        )
        return AuditEventDetails(emit=bool(bound))

    @audit_log(
        resource_type="agent_provider_key_binding",
        action="delete",
        resource_id_attr="preset_id",
        attempt_metadata=_preset_has_bindings,
    )
    async def delete_preset_bindings(self, preset_id: UUID) -> None:
        """Unbind every key from a preset being deleted, in the caller's transaction.

        Authorized by the preset delete that calls it.
        """
        await self.session.execute(
            sa.delete(AgentProviderKeyBinding).where(
                AgentProviderKeyBinding.organization_id == self.organization_id,
                AgentProviderKeyBinding.preset_id == preset_id,
            )
        )

    # The same scopes as reading the organization's default credentials.
    @require_scope("agent:read", "org:secret:read")
    async def get_bound_keys(
        self,
        *,
        workspace_id: UUID,
        preset_ids: frozenset[UUID],
        providers: frozenset[str],
    ) -> BoundKeys:
        """Return the workspace's and presets' bindings for the providers, in one query.

        A binding without a key maps to None.
        """
        statement = (
            sa.select(
                AgentProviderKeyBinding.preset_id,
                AgentProviderKeyBinding.provider,
                AgentProviderKey,
            )
            .outerjoin(
                AgentProviderKey,
                sa.and_(
                    AgentProviderKey.id == AgentProviderKeyBinding.key_id,
                    AgentProviderKey.organization_id == self.organization_id,
                ),
            )
            .where(
                AgentProviderKeyBinding.organization_id == self.organization_id,
                AgentProviderKeyBinding.workspace_id == workspace_id,
                AgentProviderKeyBinding.provider.in_(providers),
                sa.or_(
                    AgentProviderKeyBinding.preset_id.is_(None),
                    AgentProviderKeyBinding.preset_id.in_(preset_ids),
                ),
            )
        )
        rows = (await self.session.execute(statement)).tuples().all()
        return BoundKeys(
            keys={(preset_id, provider): key for preset_id, provider, key in rows}
        )
