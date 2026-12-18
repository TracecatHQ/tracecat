"""Workspace-wide case closure requirements sync."""

from collections.abc import Mapping

from pydantic import BaseModel
from sqlalchemy import select

from tracecat.authz.controls import check_scopes
from tracecat.cases.constants import RESERVED_CASE_FIELDS
from tracecat.db.models import CaseDropdownDefinition, CaseFields, Workspace
from tracecat.managed_resources.guard import managed_local_ids
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.adapters.base import (
    FlatManifestAdapter,
    ImportedResource,
    ResourceProjection,
    SyncMappingService,
    path_parts,
    ref_order,
)
from tracecat.workspace_sync.adapters.case_dropdown import CaseDropdownAdapter
from tracecat.workspace_sync.adapters.case_field import (
    CaseFieldAdapter,
    case_field_local_id,
)
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    CASE_CLOSURE_REQUIREMENTS_ROOT,
    CaseClosureRequirementsResourceSpec,
    WorkspaceManifestResources,
    WorkspaceSpec,
)


class CaseClosureRequirementsAdapter(FlatManifestAdapter):
    """Keep the whole policy in one fixed file, including when all lists are empty."""

    resource_type = SyncResourceType.CASE_CLOSURE_REQUIREMENTS
    spec_attr = "case_closure_requirements"
    model = CaseClosureRequirementsResourceSpec
    read_scope = "workspace:read"
    root_read_scopes = frozenset({"case:read"})
    update_scope = "workspace:update"
    required_entitlements = frozenset({Entitlement.CASE_ADDONS})
    root = CASE_CLOSURE_REQUIREMENTS_ROOT

    def __init__(
        self, fields: CaseFieldAdapter, dropdowns: CaseDropdownAdapter
    ) -> None:
        self.fields = fields
        self.dropdowns = dropdowns

    def path_key(self, source_id: str, spec: BaseModel) -> str:
        return "settings"

    def path_key_from_path(
        self, path: str, roots: WorkspaceManifestResources
    ) -> str | None:
        expected = [*path_parts(roots.case_closure_requirements), "settings.yml"]
        return "settings" if path_parts(path) == expected else None

    async def _field_source_ids(
        self, service: SyncMappingService, fields: CaseFields | None
    ) -> dict[str, str]:
        if fields is None:
            return {}
        assigner = await self.fields.source_id_assigner(service)
        return {
            name: assigner.assign(case_field_local_id(fields.id, name), name)
            for name, definition in sorted((fields.schema or {}).items())
            if isinstance(definition, dict)
        }

    async def project(
        self, workspace_service: SyncMappingService
    ) -> ResourceProjection:
        """Export flags using the same source ID assignment as the definitions."""
        service = workspace_service
        workspace = await service.session.scalar(
            select(Workspace).where(Workspace.id == service.workspace_id)
        )
        if workspace is None:
            return ResourceProjection(specs={}, resources=[])
        fields = await service.session.scalar(
            select(CaseFields).where(CaseFields.workspace_id == workspace.id)
        )
        field_ids = await self._field_source_ids(service, fields)
        schema = fields.schema or {} if fields is not None else {}
        names = await self.dropdowns.sync_names(service)
        required_dropdown_ids = await service.session.scalars(
            select(CaseDropdownDefinition.id).where(
                CaseDropdownDefinition.workspace_id == workspace.id,
                CaseDropdownDefinition.required_on_closure,
            )
        )
        spec = CaseClosureRequirementsResourceSpec(
            properties=sorted(
                set(
                    (workspace.settings or {}).get("case_closure_required_properties")
                    or []
                )
            ),
            fields=sorted(
                source_id
                for name, source_id in field_ids.items()
                if name not in RESERVED_CASE_FIELDS
                and schema[name].get("required_on_closure")
            ),
            dropdowns=sorted(
                names.source_ids[row_id] for row_id in required_dropdown_ids
            ),
        )
        if (
            not (spec.properties or spec.fields or spec.dropdowns)
            and "case_closure_required_properties" not in (workspace.settings or {})
            and workspace.id not in await self.source_ids_by_local_id(service)
        ):
            return ResourceProjection(specs={}, resources=[])
        return ResourceProjection(
            specs={spec.id: spec},
            resources=[self.projected_resource(spec.id, workspace.id)],
        )

    async def import_specs(
        self, workspace_service: SyncMappingService, workspace_spec: WorkspaceSpec
    ) -> list[ImportedResource]:
        """Replace the policy after the definition adapters record their mappings."""
        service = workspace_service
        spec = workspace_spec.case_closure_requirements.get("settings")
        if spec is None:
            return []
        check_scopes(service.role, "workspace:update", "case:update")
        managed_fields = await managed_local_ids(
            service.session,
            workspace_id=service.workspace_id,
            resource_type=SyncResourceType.CASE_FIELD,
        )
        managed_dropdowns = await managed_local_ids(
            service.session,
            workspace_id=service.workspace_id,
            resource_type=SyncResourceType.CASE_DROPDOWN,
        )
        workspace = await service.session.scalar(
            select(Workspace)
            .where(Workspace.id == service.workspace_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if workspace is None:
            raise ValueError("Workspace not found for case closure requirements")
        fields = await service.session.scalar(
            select(CaseFields)
            .where(CaseFields.workspace_id == workspace.id)
            .with_for_update()
        )
        field_sources = await self._field_source_ids(service, fields)
        required_fields = _resolve(
            spec.fields,
            {
                source: name
                for name, source in field_sources.items()
                if name not in RESERVED_CASE_FIELDS
            },
            "field",
        )
        dropdowns = (
            await service.session.scalars(
                select(CaseDropdownDefinition)
                .where(CaseDropdownDefinition.workspace_id == workspace.id)
                .order_by(*ref_order(CaseDropdownDefinition))
                .with_for_update()
            )
        ).all()
        dropdown_names = await self.dropdowns.sync_names(service)
        required_dropdowns = _resolve(
            spec.dropdowns, dropdown_names.local_ids, "dropdown"
        )

        workspace.settings = {
            **(workspace.settings or {}),
            "case_closure_required_properties": sorted(set(spec.properties)),
        }
        if fields is not None:
            schema = dict(fields.schema or {})
            for name in field_sources:
                if (
                    name in RESERVED_CASE_FIELDS
                    or case_field_local_id(fields.id, name) in managed_fields
                ):
                    continue
                definition = dict(schema[name])
                if name in required_fields:
                    definition["required_on_closure"] = True
                else:
                    definition.pop("required_on_closure", None)
                schema[name] = definition
            fields.schema = schema
        for dropdown in dropdowns:
            if dropdown.id not in managed_dropdowns:
                dropdown.required_on_closure = dropdown.id in required_dropdowns
        await service.session.flush()
        return [self.imported_resource(spec.id, workspace.id)]


def _resolve[T](refs: list[str], names: Mapping[str, T], kind: str) -> set[T]:
    if missing := sorted(set(refs) - names.keys()):
        raise ValueError(
            f"Case closure requirements reference unknown {kind} IDs: {', '.join(missing)}"
        )
    return {names[ref] for ref in refs}
