"""Read the workspace state the content pack's status depends on."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import orjson
from sqlalchemy import select

from tracecat.content_pack.manifest import load_manifest
from tracecat.content_pack.types import (
    Connection,
    ConnectionFacts,
    OAuthAuth,
    SecretAuth,
)
from tracecat.db.models import OAuthIntegration, Secret, WorkspaceVariable
from tracecat.integrations.enums import IntegrationStatus
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.service import SecretsService, is_external_reference
from tracecat.service import BaseWorkspaceService


@dataclass(frozen=True, slots=True)
class OAuthIntegrationFingerprint:
    """Digest inputs for one persisted OAuth integration row."""

    integration_id: str
    status: IntegrationStatus
    expires_at: datetime | None
    access_token_digest: bytes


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

    async def connection_fingerprints(
        self, *, environment: str = DEFAULT_SECRETS_ENVIRONMENT
    ) -> dict[str, str]:
        """Digest each connection's saved secrets, OAuth integration and settings.

        Any create, update or delete of those rows changes the digest, whatever
        path made the change, so a stored connection test can be matched to the
        exact state it ran against.
        """
        connections = load_manifest().connections
        secret_names = {
            auth.secret
            for c in connections
            for auth in c.auth
            if isinstance(auth, SecretAuth)
        }
        provider_ids = {
            auth.provider_id
            for c in connections
            for auth in c.auth
            if isinstance(auth, OAuthAuth)
        }
        variable_names = {c.settings.variable for c in connections if c.settings}
        secrets = {
            name: (str(secret_id), encrypted_keys)
            for name, secret_id, encrypted_keys in (
                await self.session.execute(
                    select(Secret.name, Secret.id, Secret.encrypted_keys).where(
                        Secret.workspace_id == self.workspace_id,
                        Secret.environment == environment,
                        Secret.name.in_(secret_names),
                    )
                )
            ).tuples()
        }
        integrations: dict[str, list[OAuthIntegrationFingerprint]] = {}
        for integration in (
            await self.session.execute(
                select(OAuthIntegration).where(
                    OAuthIntegration.workspace_id == self.workspace_id,
                    OAuthIntegration.provider_id.in_(provider_ids),
                )
            )
        ).scalars():
            integrations.setdefault(integration.provider_id, []).append(
                OAuthIntegrationFingerprint(
                    integration_id=str(integration.id),
                    status=integration.status,
                    expires_at=integration.expires_at,
                    access_token_digest=hashlib.sha256(
                        integration.encrypted_access_token
                    ).digest(),
                )
            )
        variables = {
            name: (str(variable_id), values)
            for name, variable_id, values in (
                await self.session.execute(
                    select(
                        WorkspaceVariable.name,
                        WorkspaceVariable.id,
                        WorkspaceVariable.values,
                    ).where(
                        WorkspaceVariable.workspace_id == self.workspace_id,
                        WorkspaceVariable.environment == environment,
                        WorkspaceVariable.name.in_(variable_names),
                    )
                )
            ).tuples()
        }
        return {
            c.id: _fingerprint(c, secrets, integrations, variables) for c in connections
        }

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
                if (value := kv.value.get_secret_value()) is not None
                and (not isinstance(value, str) or value.strip())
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
                key
                for key, value in (values or {}).items()
                if value is not None and (not isinstance(value, str) or value.strip())
            )
            for name, values in rows
        }


def _fingerprint(
    connection: Connection,
    secrets: Mapping[str, tuple[str, bytes]],
    integrations: Mapping[str, Sequence[OAuthIntegrationFingerprint]],
    variables: Mapping[str, tuple[str, Mapping[str, Any] | None]],
) -> str:
    digest = hashlib.sha256()
    for auth in connection.auth:
        match auth:
            case SecretAuth():
                secret_id, encrypted = secrets.get(auth.secret, ("absent", b""))
                digest.update(f"secret:{auth.secret}:{secret_id}:".encode())
                digest.update(encrypted)
            case OAuthAuth():
                states = integrations.get(auth.provider_id)
                if not states:
                    digest.update(f"oauth:{auth.provider_id}:absent".encode())
                else:
                    for state in sorted(states, key=lambda item: item.integration_id):
                        expiry = (
                            state.expires_at.isoformat()
                            if state.expires_at is not None
                            else None
                        )
                        digest.update(
                            (
                                f"oauth:{auth.provider_id}:{state.integration_id}:"
                                f"{state.status}:{expiry}:"
                            ).encode()
                        )
                        digest.update(state.access_token_digest)
        digest.update(b"\0")
    if connection.settings is not None:
        variable_id, values = variables.get(
            connection.settings.variable, ("absent", None)
        )
        digest.update(f"vars:{connection.settings.variable}:{variable_id}:".encode())
        digest.update(orjson.dumps(values or {}, option=orjson.OPT_SORT_KEYS))
    return digest.hexdigest()
