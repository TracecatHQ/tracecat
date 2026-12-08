"""Secret metadata resource adapter (key names only; never secret values)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from typing import TypedDict

import sqlalchemy as sa
from pydantic import BaseModel, SecretStr
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from tracecat_ee.secrets.references.service import SecretReferencesService
from tracecat_ee.secrets.stores.backends import (
    get_backend,
    parse_store_config,
    store_is_ready,
)

from tracecat.db.models import OrganizationSecretStore, Secret
from tracecat.exceptions import TracecatAuthorizationError, TracecatValidationError
from tracecat.secrets.enums import SecretSource, SecretType, is_external_source
from tracecat.secrets.schemas import (
    EXPRESSION_SECRET_NAME_PATTERN,
    SecretKeyMapping,
    SecretKeyValue,
)
from tracecat.secrets.service import (
    SecretsService,
    is_external_reference,
    secret_key_names,
)
from tracecat.sync import (
    PullDiagnostic,
    SecretStoreMappingAffectedSecret,
    SecretStoreMappingCandidate,
    SecretStoreMappingRequirement,
    SecretStoreMappingRequirementReason,
)
from tracecat.tiers.entitlements import check_entitlement
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.adapters.base import (
    EnvironmentScopedManifestAdapter,
    ImportedResource,
    NameSwapPlan,
    ProjectedResource,
    ResourceDependencyRefs,
    ResourceProjection,
    SyncMappingService,
)
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    SECRET_METADATA_ROOT,
    SecretMetadataResourceSpec,
    WorkspaceSpec,
)
from tracecat.workspace_sync.types import CorrelatedSecretStores, PathsByType


class SecretMetadataAdapter(EnvironmentScopedManifestAdapter):
    """Sync adapter for secret metadata: key names only, never secret values."""

    resource_type = SyncResourceType.SECRET_METADATA
    spec_attr = "secret_metadata"
    model = SecretMetadataResourceSpec
    read_scope = "secret:read"
    create_scope = "secret:create"
    update_scope = "secret:update"
    root = SECRET_METADATA_ROOT
    import_identity_attrs = ("environment", "name")
    import_identity_noun = "target"

    async def project(
        self, workspace_service: SyncMappingService
    ) -> ResourceProjection:
        """Project secrets into specs, emitting only key names, not their values."""
        stmt = self._projection_stmt(workspace_service)
        secrets = list((await workspace_service.session.execute(stmt)).scalars().all())
        return await self._projection_from_secrets(workspace_service, secrets)

    async def project_dependency_refs(
        self,
        workspace_service: SyncMappingService,
        refs: ResourceDependencyRefs,
    ) -> ResourceProjection:
        """Project secret metadata selected directly or referenced by name."""
        # "Select all" short-circuits to the full projection.
        if refs.select_all:
            return await self.project(workspace_service)
        # No selectors of any kind means there is nothing to project.
        if not refs.local_ids and not refs.source_ids and not refs.names:
            return ResourceProjection(specs={}, resources=[])

        local_ids = set(refs.local_ids)
        # Resolve source ids to their local secret ids and fold them in, so all
        # id-based selectors collapse into a single set of local ids.
        if refs.source_ids:
            local_ids.update(
                (
                    await self.local_ids_by_source_id(
                        workspace_service,
                        refs.source_ids,
                    )
                ).values()
            )
        # Each selector kind contributes its own predicate; they are ORed below
        # so a secret matching any selector is projected.
        predicates = []
        if local_ids:
            predicates.append(Secret.id.in_(local_ids))
        if refs.names:
            predicates.append(Secret.name.in_(refs.names))
        # Selectors may exist yet resolve to nothing (e.g. unknown source ids).
        if not predicates:
            return ResourceProjection(specs={}, resources=[])
        stmt = self._projection_stmt(workspace_service).where(sa.or_(*predicates))
        secrets = list((await workspace_service.session.execute(stmt)).scalars().all())
        return await self._projection_from_secrets(workspace_service, secrets)

    def _projection_stmt(
        self, workspace_service: SyncMappingService
    ) -> sa.Select[tuple[Secret]]:
        """Build the base secret metadata projection query."""
        return (
            select(Secret)
            .options(selectinload(Secret.store))
            .where(Secret.workspace_id == workspace_service.workspace_id)
            .order_by(Secret.environment.asc(), Secret.name.asc(), Secret.id.asc())
        )

    async def _projection_from_secrets(
        self,
        workspace_service: SyncMappingService,
        secrets: list[Secret],
    ) -> ResourceProjection:
        """Build sync specs from secret rows."""
        secret_service = SecretsService(
            session=workspace_service.session, role=workspace_service.role
        )
        assigner = await self.source_id_assigner(workspace_service)
        specs: dict[str, BaseModel] = {}
        resources: list[ProjectedResource] = []
        for secret in secrets:
            source_id = assigner.assign_environment(
                secret.id, secret.environment, secret.name
            )
            # Only key NAMES are read; secret values are never read back out
            # or serialized into the projected spec. AWS-backed rows return
            # their declared keys without any remote call.
            keys = sorted(secret_key_names(secret_service, secret))
            specs[source_id] = SecretMetadataResourceSpec(
                id=source_id,
                name=secret.name,
                environment=secret.environment,
                secret_type=secret.type,
                keys=keys,
                tags=sorted((secret.tags or {}).keys()),
                description=secret.description,
                **_external_reference_fields(secret),
            )
            resources.append(self.projected_resource(source_id, secret.id))
        return ResourceProjection(specs=specs, resources=resources)

    async def correlate_store_names(
        self,
        workspace_service: SyncMappingService,
        secret_metadata: dict[str, SecretMetadataResourceSpec],
        *,
        paths: PathsByType,
        requested_store_mappings: Mapping[str, uuid.UUID | None] | None = None,
    ) -> CorrelatedSecretStores:
        """Point AWS-backed specs at authorized stores before preview or import.

        A store name matching a usable authorized store resolves as is. A chosen
        store replaces the name for every secret that uses it. Names left
        unmatched are returned as requirements without blocking; those secrets
        import unlinked. A name mapped to ``None`` skips matching and imports
        unlinked. Secrets already linked here keep that link.
        """
        requested = requested_store_mappings or {}
        existing = await self._existing_secrets(
            workspace_service, secret_metadata, batch_source_ids=secret_metadata
        )
        source_conflicts = self._source_conflicts(secret_metadata, existing, paths)
        # Specs exported before references were synced keep the reference
        # import preserves, so preview and apply see the same secret.
        secret_metadata = {
            source_id: (
                _kept_reference_spec(spec, secret)
                if (secret := existing.get(source_id)) is not None
                and _is_compatible_legacy_spec(spec, secret)
                else spec
            )
            for source_id, spec in secret_metadata.items()
        }
        by_store: dict[str, list[tuple[str, SecretMetadataResourceSpec]]] = {}
        for source_id, spec in sorted(secret_metadata.items()):
            if is_external_source(spec.source) and spec.store:
                by_store.setdefault(spec.store, []).append((source_id, spec))

        diagnostics = [
            PullDiagnostic(
                workflow_path="",
                workflow_title=None,
                error_type="validation",
                message=(
                    f"Secret store mapping for {name!r} does not appear in this "
                    "repository snapshot."
                ),
                details={
                    "code": "secret_store_mapping_source_not_found",
                    "store": name,
                },
            )
            for name in sorted(set(requested) - set(by_store))
        ]
        external = {
            source_id: spec
            for source_id, spec in sorted(secret_metadata.items())
            if is_external_source(spec.source)
        }
        if external and not await workspace_service.has_entitlement(
            Entitlement.EXTERNAL_SECRET_STORES
        ):
            diagnostics.append(
                PullDiagnostic(
                    workflow_path=self.path_in(paths, next(iter(external))),
                    workflow_title=None,
                    error_type="dependency",
                    message=(
                        "Externally backed secrets require the "
                        f"{Entitlement.EXTERNAL_SECRET_STORES.value!r} entitlement."
                    ),
                    details={
                        "code": "entitlement_required",
                        "entitlement": Entitlement.EXTERNAL_SECRET_STORES.value,
                    },
                )
            )
            return CorrelatedSecretStores(secret_metadata, diagnostics, [])
        diagnostics.extend(source_conflicts)
        if not external:
            return CorrelatedSecretStores(secret_metadata, diagnostics, [])

        stores = [
            store
            for store in await SecretReferencesService(
                session=workspace_service.session, role=workspace_service.role
            ).list_all_authorized_stores()
            if _is_usable_store(store)
        ]
        stores_by_name = {store.name: store for store in stores}
        stores_by_id = {store.id: store for store in stores}
        candidates = [
            SecretStoreMappingCandidate(
                store_id=store.id,
                name=store.name,
                region=(store.config or {}).get("region"),
            )
            for store in stores
        ]

        correlated = dict(secret_metadata)
        requirements: list[SecretStoreMappingRequirement] = []
        for source_id, spec in external.items():
            secret = existing.get(source_id)
            if not spec.store and secret is not None and _is_linked(secret):
                correlated[source_id] = self._kept_linked_reference(
                    source_id, spec, secret, stores_by_id, diagnostics, paths
                )
        for name, specs in sorted(by_store.items()):
            if name in requested and requested[name] is None:
                for source_id, spec in specs:
                    secret = existing.get(source_id)
                    correlated[source_id] = (
                        self._kept_linked_reference(
                            source_id, spec, secret, stores_by_id, diagnostics, paths
                        )
                        if secret is not None and _is_linked(secret)
                        else spec.model_copy(update={"store": None})
                    )
                continue
            target_id = requested.get(name)
            store = (
                stores_by_id.get(target_id)
                if target_id is not None
                else stores_by_name.get(name)
            )
            if store is None:
                reason: SecretStoreMappingRequirementReason = (
                    "invalid_selection" if target_id is not None else "unresolved"
                )
                # Secrets already linked here keep their store and reference,
                # so preview and validate exactly what import will keep.
                affected: list[tuple[str, SecretMetadataResourceSpec]] = []
                for source_id, spec in specs:
                    secret = existing.get(source_id)
                    if secret is None or not _is_linked(secret):
                        affected.append((source_id, spec))
                        if reason == "unresolved":
                            # Import leaves these unlinked; preview the same.
                            correlated[source_id] = spec.model_copy(
                                update={"store": None}
                            )
                    elif reason == "unresolved":
                        correlated[source_id] = self._kept_linked_reference(
                            source_id, spec, secret, stores_by_id, diagnostics, paths
                        )
                if not affected and reason == "unresolved":
                    continue
                requirement = self._store_requirement(
                    name, reason, candidates, affected or specs, paths=paths
                )
                requirements.append(requirement)
                if reason == "invalid_selection":
                    diagnostics.append(
                        PullDiagnostic(
                            workflow_path=self.path_in(paths, specs[0][0]),
                            workflow_title=None,
                            error_type="dependency",
                            message=requirement.message,
                            details={
                                "code": "secret_store_mapping_invalid",
                                "store": name,
                            },
                        )
                    )
                continue
            incompatible: list[tuple[str, SecretMetadataResourceSpec]] = []
            for source_id, spec in specs:
                if diagnostic := self._reference_diagnostic(
                    source_id, spec, store, paths
                ):
                    diagnostics.append(diagnostic)
                    incompatible.append((source_id, spec))
                    continue
                if spec.store != store.name:
                    correlated[source_id] = spec.model_copy(
                        update={"store": store.name}
                    )
            if incompatible:
                requirements.append(
                    self._store_requirement(
                        name,
                        "invalid_selection",
                        candidates,
                        incompatible,
                        paths=paths,
                        message=(
                            f"Store {store.name!r} can't read every secret that "
                            f"uses {name!r}. Choose another store."
                            if store.name != name
                            else f"Store {name!r} can't read every secret that "
                            "uses it. Choose another store."
                        ),
                    )
                )
        return CorrelatedSecretStores(correlated, diagnostics, requirements)

    def _source_conflicts(
        self,
        secret_metadata: Mapping[str, SecretMetadataResourceSpec],
        existing: Mapping[str, Secret],
        paths: PathsByType,
    ) -> list[PullDiagnostic]:
        """Report specs whose target secret import rejects for its source."""
        diagnostics: list[PullDiagnostic] = []
        for source_id, spec in sorted(secret_metadata.items()):
            if (secret := existing.get(source_id)) is None:
                continue
            message: str | None = None
            if is_external_source(spec.source):
                if not is_external_reference(secret):
                    message = (
                        f"Secret {spec.name!r} is externally backed, but {secret.name!r} "
                        "is stored in Tracecat in this workspace. Delete or "
                        "rename that secret first."
                    )
            elif is_external_reference(secret):
                if not _is_compatible_legacy_spec(spec, secret):
                    message = (
                        f"Secret {spec.name!r} is stored in Tracecat in this "
                        f"repository, but {secret.name!r} is externally backed in this "
                        "workspace. Change its keys, type, or name in this "
                        "workspace instead."
                    )
            if message is not None:
                diagnostics.append(
                    PullDiagnostic(
                        workflow_path=self.path_in(paths, source_id),
                        workflow_title=None,
                        error_type="validation",
                        message=message,
                        details={"code": "secret_source_conflict"},
                    )
                )
        return diagnostics

    def _kept_linked_reference(
        self,
        source_id: str,
        spec: SecretMetadataResourceSpec,
        secret: Secret,
        stores_by_id: Mapping[uuid.UUID, OrganizationSecretStore],
        diagnostics: list[PullDiagnostic],
        paths: PathsByType,
    ) -> SecretMetadataResourceSpec:
        """Return the reference import keeps for ``secret``, checking it."""
        kept = _kept_reference_spec(spec, secret)
        linked_store = stores_by_id.get(secret.store_id) if secret.store_id else None
        if linked_store is not None and (
            diagnostic := self._reference_diagnostic(
                source_id, kept, linked_store, paths
            )
        ):
            diagnostics.append(diagnostic)
        return kept

    def _store_requirement(
        self,
        name: str,
        reason: SecretStoreMappingRequirementReason,
        candidates: list[SecretStoreMappingCandidate],
        specs: list[tuple[str, SecretMetadataResourceSpec]],
        *,
        paths: PathsByType,
        message: str | None = None,
    ) -> SecretStoreMappingRequirement:
        if message is None and reason == "invalid_selection":
            message = (
                f"The store chosen for {name!r} isn't authorized for this workspace."
            )
        elif message is None:
            message = f"No store named {name!r} is authorized for this workspace."
        return SecretStoreMappingRequirement(
            source_store=name,
            reason=reason,
            message=message,
            candidates=candidates,
            affected_secrets=[
                SecretStoreMappingAffectedSecret(
                    secret_name=spec.name,
                    environment=spec.environment,
                    path=self.path_in(paths, source_id),
                )
                for source_id, spec in specs
            ],
        )

    def _reference_diagnostic(
        self,
        source_id: str,
        spec: SecretMetadataResourceSpec,
        store: OrganizationSecretStore,
        paths: PathsByType,
    ) -> PullDiagnostic | None:
        """Return why ``store`` can't read ``spec``'s reference, if it can't.

        Covers what import refuses, so preview reports it before apply.
        """
        if spec.remote_reference is None:
            return None
        try:
            if store.provider != spec.source:
                raise ValueError(
                    f"the secret reads from {spec.source}, but the store is a "
                    f"{store.provider} store."
                )
            SecretReferencesService.validate_reference(store, spec.remote_reference)
        except ValueError as e:
            return PullDiagnostic(
                workflow_path=self.path_in(paths, source_id),
                workflow_title=None,
                error_type="validation",
                message=f"Secret {spec.name!r} can't use store {store.name!r}: {e}",
                details={
                    "code": "secret_store_reference_invalid",
                    "store": store.name,
                },
            )
        return None

    async def _existing_secrets(
        self,
        workspace_service: SyncMappingService,
        specs: Mapping[str, SecretMetadataResourceSpec],
        *,
        batch_source_ids: Iterable[str],
    ) -> dict[str, Secret]:
        """Resolve the secret each spec imports into, as ``_secret_for_import`` does.

        Sync mappings win so renames and swaps keep their rows. Specs with no
        mapped row fall back to (name, environment), skipping rows mapped to any
        source in ``batch_source_ids``: import parks or keeps those for their
        own source before its fallback runs.
        """
        if not specs:
            return {}
        local_ids = await self.local_ids_by_source_id(
            workspace_service, batch_source_ids
        )
        rows_by_id: dict[uuid.UUID, Secret] = {}
        if local_ids:
            rows = await workspace_service.session.execute(
                select(Secret)
                .options(selectinload(Secret.store))
                .where(
                    Secret.workspace_id == workspace_service.workspace_id,
                    Secret.id.in_(set(local_ids.values())),
                )
            )
            rows_by_id = {row.id: row for row in rows.scalars()}
        resolved = {
            source_id: rows_by_id[local_id]
            for source_id, local_id in local_ids.items()
            if source_id in specs and local_id in rows_by_id
        }
        unmapped = {
            source_id: spec
            for source_id, spec in specs.items()
            if source_id not in resolved
        }
        if unmapped:
            rows = await workspace_service.session.execute(
                select(Secret)
                .options(selectinload(Secret.store))
                .where(
                    Secret.workspace_id == workspace_service.workspace_id,
                    Secret.id.not_in(set(local_ids.values())),
                    sa.tuple_(Secret.name, Secret.environment).in_(
                        {(spec.name, spec.environment) for spec in unmapped.values()}
                    ),
                )
            )
            by_identity = {(row.name, row.environment): row for row in rows.scalars()}
            for source_id, spec in unmapped.items():
                if (row := by_identity.get((spec.name, spec.environment))) is not None:
                    resolved[source_id] = row
        return resolved

    async def import_specs(
        self,
        workspace_service: SyncMappingService,
        workspace_spec: WorkspaceSpec,
    ) -> list[ImportedResource]:
        """Reconcile secret metadata specs, preserving existing key values.

        Existing values are retained for keys already present on the secret;
        keys new to the spec are created with an empty value to be filled in
        later.
        """
        secret_metadata = workspace_spec.secret_metadata
        if not secret_metadata:
            return []

        imported: list[ImportedResource] = []
        secret_service = SecretsService(
            session=workspace_service.session, role=workspace_service.role
        )
        # Secrets are unique per (environment, name): reject duplicate targets,
        # then park identity-changing rows under temporary names so an in-batch
        # swap doesn't trip the unique constraint mid-flush.
        swap = await self.plan_name_swap(
            workspace_service,
            targets={
                source_id: spec.name for source_id, spec in secret_metadata.items()
            },
            target_scopes={
                source_id: spec.environment
                for source_id, spec in secret_metadata.items()
            },
            model=Secret,  # ty: ignore[invalid-argument-type]
            name_column=Secret.name,
            scope_column=Secret.environment,
            noun="name",
            kind_label="Secret metadata",
            owner_label="secret",
        )

        references: SecretReferencesService | None = None
        if any(is_external_source(spec.source) for spec in secret_metadata.values()):
            await check_entitlement(
                workspace_service.session,
                workspace_service.role,
                Entitlement.EXTERNAL_SECRET_STORES,
                use_cache=False,
            )
            references = SecretReferencesService(
                session=workspace_service.session, role=workspace_service.role
            )
        stores_by_name: dict[str, OrganizationSecretStore | None] = {}

        for source_id, spec in sorted(secret_metadata.items()):
            secret = await self._secret_for_import(
                workspace_service,
                source_id=source_id,
                spec=spec,
                swap=swap,
            )
            if references is not None and is_external_source(spec.source):
                secret = await self._import_external_reference(
                    workspace_service,
                    references=references,
                    stores_by_name=stores_by_name,
                    source_id=source_id,
                    spec=spec,
                    secret=secret,
                )
                imported.append(self.imported_resource(source_id, secret.id))
                continue
            # Pull the current decrypted values so existing keys keep their
            # secret values across the sync; the spec only carries key names.
            existing_values: dict[str, SecretStr] = {}
            if secret is not None and is_external_reference(secret):
                # A spec without a reference (exported before references were
                # synced) can only change metadata. The store owns the values,
                # so reject keys or type that disagree instead of reporting a
                # silent partial import.
                declared_keys = sorted(secret_key_names(secret_service, secret))
                spec_type = SecretType(spec.secret_type or SecretType.CUSTOM.value)
                if sorted(spec.keys) != declared_keys or spec_type != secret.type:
                    raise ValueError(
                        f"Secret metadata sync source id {source_id!r} targets an "
                        f"externally backed secret {secret.name!r}; its keys and "
                        "type must be changed in the target workspace, not synced."
                    )
                _require_reference_name(source_id, spec.name)
                secret.name = spec.name
                secret.environment = spec.environment
                secret.tags = dict.fromkeys(spec.tags, "") if spec.tags else None
                secret.description = spec.description
                workspace_service.session.add(secret)
                await workspace_service.session.flush()
                imported.append(self.imported_resource(source_id, secret.id))
                continue
            if secret is not None:
                existing_values = {
                    key_value.key: key_value.value
                    for key_value in secret_service.decrypt_keys(secret.encrypted_keys)
                }

            # Build the new key set from the spec: preserve the value of any key
            # already present, and give keys new to the spec an empty value.
            key_values = [
                SecretKeyValue(
                    key=key,
                    value=existing_values.get(key, SecretStr("")),
                )
                for key in spec.keys
            ]
            # Re-encrypt the reconciled key/value pairs before persisting.
            encrypted_keys = secret_service.encrypt_keys(key_values)
            secret_type = SecretType(spec.secret_type or SecretType.CUSTOM.value).value
            # Tags are stored as a name-keyed dict with empty values.
            tags = dict.fromkeys(spec.tags, "") if spec.tags else None
            # No matching row: create a brand-new secret from the spec.
            if secret is None:
                secret = Secret(
                    workspace_id=workspace_service.workspace_id,
                    name=spec.name,
                    type=secret_type,
                    encrypted_keys=encrypted_keys,
                    environment=spec.environment,
                    tags=tags,
                    description=spec.description,
                )
            else:
                # Matched an existing row: update it in place to the spec.
                secret.name = spec.name
                secret.environment = spec.environment
                secret.type = secret_type
                secret.encrypted_keys = encrypted_keys
                secret.tags = tags
                secret.description = spec.description
            workspace_service.session.add(secret)
            await workspace_service.session.flush()
            imported.append(self.imported_resource(source_id, secret.id))
        return imported

    async def _import_external_reference(
        self,
        workspace_service: SyncMappingService,
        *,
        references: SecretReferencesService,
        stores_by_name: dict[str, OrganizationSecretStore | None],
        source_id: str,
        spec: SecretMetadataResourceSpec,
        secret: Secret | None,
    ) -> Secret:
        """Create or update an externally backed secret from its synced reference.

        The store is matched by name among the stores authorized for the
        target workspace. Without a match the secret keeps a store it is
        already linked to, or is imported without one so it can be linked
        manually.
        """
        if spec.remote_reference is None or spec.key_mapping is None:
            raise ValueError(
                f"Secret metadata sync source id {source_id!r} is missing its "
                "remote_reference or key_mapping."
            )
        if secret is not None and not is_external_reference(secret):
            raise ValueError(
                f"Secret metadata sync source id {source_id!r} is externally backed, but "
                f"{secret.name!r} is stored in Tracecat in this workspace. Delete "
                "or rename that secret first."
            )
        if SecretType(spec.secret_type or SecretType.CUSTOM.value) != SecretType.CUSTOM:
            raise ValueError(
                f"Secret metadata sync source id {source_id!r} is externally "
                "backed; externally backed secrets must use the custom type."
            )
        _require_reference_name(source_id, spec.name)
        store = await _authorized_store_named(references, stores_by_name, spec.store)
        tags = dict.fromkeys(spec.tags, "") if spec.tags else None
        if store is None and secret is not None and secret.store_id is not None:
            # Linked to a store manually in this workspace; keep that link.
            secret.name = spec.name
            secret.environment = spec.environment
            secret.tags = tags
            secret.description = spec.description
            workspace_service.session.add(secret)
            await workspace_service.session.flush()
            return secret
        source = SecretSource(spec.source)
        if store is not None:
            if store.provider != source:
                raise ValueError(
                    f"Secret metadata sync source id {source_id!r} reads from "
                    f"{source.value}, but store {store.name!r} is a "
                    f"{store.provider} store."
                )
            try:
                references.validate_reference(store, spec.remote_reference)
            except ValueError as e:
                raise ValueError(
                    f"Secret metadata sync source id {source_id!r}: {e}"
                ) from e

        if secret is None:
            secret = Secret(
                workspace_id=workspace_service.workspace_id,
                name=spec.name,
                type=SecretType.CUSTOM.value,
                encrypted_keys=references.encrypt_keys([]),
                environment=spec.environment,
                tags=tags,
                description=spec.description,
                source=source.value,
            )
        else:
            secret.name = spec.name
            secret.environment = spec.environment
            secret.tags = tags
            secret.description = spec.description
            secret.source = source.value
        secret.store_id = store.id if store is not None else None
        secret.remote_reference = spec.remote_reference
        secret.remote_key_mapping = spec.key_mapping.model_dump(mode="json")
        workspace_service.session.add(secret)
        await workspace_service.session.flush()
        return secret

    async def _secret_for_import(
        self,
        workspace_service: SyncMappingService,
        *,
        source_id: str,
        spec: SecretMetadataResourceSpec,
        swap: NameSwapPlan[Secret],  # ty: ignore[invalid-type-arguments]
    ) -> Secret | None:
        """Resolve the existing secret a spec maps to, by source id then name/env.

        When matched by source id, verifies ``spec``'s name and environment are
        still free before reusing the row. Returns ``None`` when nothing matches.
        """
        # Prefer the sync-mapping match: it pins the spec to the same row across
        # renames, so a spec can move name/environment without losing identity.
        secret = swap.mapped_by_source_id.get(source_id) or (
            await self._secret_by_source_id(workspace_service, source_id=source_id)
        )
        if secret is not None:
            return secret

        # No mapping yet: fall back to matching an existing secret by its
        # (name, environment) identity. Returns None when nothing matches.
        return await workspace_service.session.scalar(
            select(Secret).where(
                Secret.workspace_id == workspace_service.workspace_id,
                Secret.name == spec.name,
                Secret.environment == spec.environment,
            )
        )

    async def _secret_by_source_id(
        self,
        workspace_service: SyncMappingService,
        *,
        source_id: str,
    ) -> Secret | None:
        """Load the secret mapped to ``source_id`` via the sync mapping, if any."""
        return await self._row_by_source_id(
            workspace_service,
            source_id=source_id,
            model=Secret,  # ty: ignore[invalid-argument-type]
        )


async def _authorized_store_named(
    references: SecretReferencesService,
    stores_by_name: dict[str, OrganizationSecretStore | None],
    name: str | None,
) -> OrganizationSecretStore | None:
    """Return the usable authorized store with ``name``, or None."""
    if name is None:
        return None
    if name not in stores_by_name:
        try:
            store = await references.get_authorized_store_by_name(name)
        except TracecatAuthorizationError:
            store = None
        stores_by_name[name] = (
            store if store is not None and _is_usable_store(store) else None
        )
    return stores_by_name[name]


def _is_usable_store(store: OrganizationSecretStore) -> bool:
    """Whether workflows can resolve references through ``store``."""
    if not store.enabled:
        return False
    try:
        return store_is_ready(
            get_backend(store.provider),
            parse_store_config(store),
            has_access_token=store.encrypted_access_token is not None,
        )
    except (TracecatValidationError, ValueError):
        # Unknown provider or a config that no longer parses.
        return False


def _is_linked(secret: Secret) -> bool:
    """Whether ``secret`` is an external reference linked to a store here."""
    return is_external_reference(secret) and secret.store_id is not None


class _ExternalReferenceFields(TypedDict, total=False):
    source: SecretSource
    store: str
    remote_reference: str | None
    key_mapping: SecretKeyMapping


def _external_reference_fields(secret: Secret) -> _ExternalReferenceFields:
    """Return the synced reference of an externally backed secret, never its values."""
    if not is_external_reference(secret):
        return {}
    fields: _ExternalReferenceFields = {
        "source": SecretSource(secret.source),
        "remote_reference": secret.remote_reference,
        "key_mapping": SecretKeyMapping.model_validate(secret.remote_key_mapping or {}),
    }
    if secret.store is not None:
        fields["store"] = secret.store.name
    return fields


def _is_compatible_legacy_spec(
    spec: SecretMetadataResourceSpec, secret: Secret
) -> bool:
    """Whether a spec without a reference can update externally backed ``secret``.

    Import only syncs metadata onto it, so its keys, type and name must
    already fit the reference.
    """
    if is_external_source(spec.source) or not is_external_reference(secret):
        return False
    declared_keys = SecretKeyMapping.model_validate(
        secret.remote_key_mapping or {}
    ).output_keys()
    spec_type = SecretType(spec.secret_type or SecretType.CUSTOM.value)
    return (
        sorted(spec.keys) == sorted(declared_keys)
        and spec_type == secret.type
        and re.fullmatch(EXPRESSION_SECRET_NAME_PATTERN, spec.name) is not None
    )


def _kept_reference_spec(
    spec: SecretMetadataResourceSpec, secret: Secret
) -> SecretMetadataResourceSpec:
    """Return ``spec`` with the store, reference and keys ``secret`` keeps."""
    fields = _external_reference_fields(secret)
    key_mapping = fields.get("key_mapping")
    return spec.model_copy(
        update={
            **fields,
            "keys": sorted(key_mapping.output_keys()) if key_mapping else spec.keys,
        }
    )


def _require_reference_name(source_id: str, name: str) -> None:
    """Reject names that externally backed secrets can't use."""
    if not re.fullmatch(EXPRESSION_SECRET_NAME_PATTERN, name):
        raise ValueError(
            f"Secret metadata sync source id {source_id!r} names an externally "
            f"backed secret {name!r}; externally backed secret names must be snake_case "
            "and start with a letter or underscore."
        )
