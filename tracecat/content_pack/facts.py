"""Read the workspace state the content pack's status depends on."""

from __future__ import annotations

from sqlalchemy import select

from tracecat.content_pack.manifest import load_manifest
from tracecat.content_pack.types import ConnectionFacts, OAuthAuth, SecretAuth
from tracecat.db.models import OAuthIntegration, Secret, WorkspaceVariable
from tracecat.integrations.enums import IntegrationStatus
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.service import SecretsService, is_external_reference
from tracecat.service import BaseWorkspaceService


class ContentPackFactsService(BaseWorkspaceService):
    """Read the secrets, OAuth integrations and variables the content pack uses.

    Reads in the ``default`` environment, where the wizard writes. Reads rows
    directly, like the provider credential checks, so computing status never
    needs ``secret:read`` and works for executor roles at run time.
    """

    service_name = "content_pack_facts"

    async def connection_facts(
        self, *, environment: str = DEFAULT_SECRETS_ENVIRONMENT
    ) -> ConnectionFacts:
        manifest = load_manifest()
        secret_names: set[str] = set()
        oauth_providers: set[str] = set()
        variable_names: set[str] = set()
        for connection in manifest.connections:
            for auth in connection.auth:
                match auth:
                    case SecretAuth():
                        secret_names.add(auth.secret)
                    case OAuthAuth():
                        oauth_providers.add(auth.provider_id)
            if connection.settings is not None:
                variable_names.add(connection.settings.variable)
        return ConnectionFacts(
            populated_secret_keys=await self._populated_secret_keys(
                secret_names, environment=environment
            ),
            connected_oauth_providers=await self._connected_oauth_providers(
                oauth_providers
            ),
            set_variable_keys=await self._set_variable_keys(
                variable_names, environment=environment
            ),
        )

    async def _populated_secret_keys(
        self, names: set[str], *, environment: str = DEFAULT_SECRETS_ENVIRONMENT
    ) -> dict[str, frozenset[str]]:
        secrets = (
            await self.session.execute(
                select(Secret).where(
                    Secret.workspace_id == self.workspace_id,
                    Secret.environment == environment,
                    Secret.name.in_(names),
                )
            )
        ).scalars()
        decryptor = SecretsService(self.session, role=self.role)
        populated: dict[str, frozenset[str]] = {}
        for secret in secrets:
            if is_external_reference(secret):
                # Values live in the external store; the declared keys count.
                populated[secret.name] = frozenset(decryptor.secret_key_names(secret))
                continue
            # Imports seed empty placeholder values, so a key only counts once
            # it holds a value.
            populated[secret.name] = frozenset(
                kv.key
                for kv in decryptor.decrypt_keys(secret.encrypted_keys)
                if kv.value.get_secret_value()
            )
        return populated

    async def _connected_oauth_providers(self, providers: set[str]) -> frozenset[str]:
        integrations = (
            await self.session.execute(
                select(OAuthIntegration).where(
                    OAuthIntegration.workspace_id == self.workspace_id,
                    OAuthIntegration.provider_id.in_(providers),
                )
            )
        ).scalars()
        return frozenset(
            integration.provider_id
            for integration in integrations
            if integration.status == IntegrationStatus.CONNECTED
        )

    async def _set_variable_keys(
        self, names: set[str], *, environment: str = DEFAULT_SECRETS_ENVIRONMENT
    ) -> dict[str, frozenset[str]]:
        rows = (
            await self.session.execute(
                select(WorkspaceVariable.name, WorkspaceVariable.values).where(
                    WorkspaceVariable.workspace_id == self.workspace_id,
                    WorkspaceVariable.environment == environment,
                    WorkspaceVariable.name.in_(names),
                )
            )
        ).tuples()
        return {
            name: frozenset(
                key for key, value in (values or {}).items() if value not in (None, "")
            )
            for name, values in rows
        }
