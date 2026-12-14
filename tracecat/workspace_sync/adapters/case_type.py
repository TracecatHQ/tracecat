"""Case type resource adapter."""

from __future__ import annotations

import uuid

from pydantic import BaseModel
from sqlalchemy import select

from tracecat.case_types.schemas import (
    CaseTypeCreate,
    CaseTypeDefinition,
    CaseTypeUpdate,
)
from tracecat.case_types.service import CaseTypesService
from tracecat.cases.service import CaseFieldsService
from tracecat.content_pack.constants import CONTENT_PACK_SOURCE_ID_PREFIX
from tracecat.db.models import CaseType, CaseTypeVersion, ResponseAction, Table
from tracecat.exceptions import TracecatValidationError
from tracecat.sync import PullDiagnostic
from tracecat.workspace_sync.adapters.base import (
    FlatManifestAdapter,
    ImportedResource,
    ProjectedResource,
    ResourceProjection,
    SyncMappingService,
)
from tracecat.workspace_sync.adapters.response_action import ResponseActionAdapter
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    CASE_TYPE_ROOT,
    CaseTypeResourceSpec,
    WorkspaceSpec,
)
from tracecat.workspace_sync.types import PathsByType

# Only used to read response action sync mappings.
_RESPONSE_ACTION_MAPPINGS = ResponseActionAdapter()


class CaseTypeAdapter(FlatManifestAdapter):
    """Sync adapter for case types.

    A file holds the latest version of a case type. Fields and tables are
    written by name and response actions by their ref. A pull also reads a
    response action named by its Git source id, as files from before refs
    do. A pull whose
    definition differs from the latest version saves a new version, so cases
    keep the version they were created with.
    """

    resource_type = SyncResourceType.CASE_TYPE
    spec_attr = "case_types"
    model = CaseTypeResourceSpec
    read_scope = "case:read"
    create_scope = "case:create"
    update_scope = "case:update"
    root = CASE_TYPE_ROOT
    path_name_attr = "ref"
    import_identity_attrs = ("ref",)
    import_identity_noun = "ref"
    adopts_by_import_identity = True

    async def project(
        self, workspace_service: SyncMappingService
    ) -> ResourceProjection:
        """Project the latest version of each case type into a spec."""
        rows = (
            await workspace_service.session.execute(
                select(CaseType, CaseTypeVersion)
                .join(
                    CaseTypeVersion,
                    (CaseTypeVersion.case_type_id == CaseType.id)
                    & (CaseTypeVersion.version == CaseType.latest_version),
                )
                .where(CaseType.workspace_id == workspace_service.workspace_id)
                .order_by(CaseType.ref.asc(), CaseType.id.asc())
            )
        ).tuples()
        mapped = await self.source_ids_by_local_id(workspace_service)
        rows = list(rows)
        action_rows = await workspace_service.session.execute(
            select(ResponseAction.id, ResponseAction.ref).where(
                ResponseAction.workspace_id == workspace_service.workspace_id
            )
        )
        action_refs: dict[uuid.UUID | str, uuid.UUID | str] = dict(
            action_rows.tuples().all()
        )

        specs: dict[str, BaseModel] = {}
        resources: list[ProjectedResource] = []
        for case_type, version in rows:
            definition = CaseTypeDefinition.model_validate(
                version.definition
            ).with_response_actions(action_refs)
            # An unmapped case type's Git id is its own row id
            source_id = mapped.get(case_type.id) or str(case_type.id)
            specs[source_id] = CaseTypeResourceSpec(
                id=source_id,
                ref=case_type.ref,
                name=case_type.name,
                description=case_type.description,
                icon=case_type.icon,
                icon_color=case_type.icon_color,
                fields=definition.fields,
                tables=definition.tables,
                task_groups=definition.task_groups,
                tasks=definition.tasks,
            )
            resources.append(self.projected_resource(source_id, case_type.id))
        return ResourceProjection(specs=specs, resources=resources)

    async def reference_diagnostics(
        self,
        workspace_service: SyncMappingService,
        spec: WorkspaceSpec,
        *,
        paths: PathsByType,
    ) -> list[PullDiagnostic]:
        """Block pulls whose case types name something found nowhere.

        A field, table or response action resolves in the incoming commit
        first, then in the workspace.
        """
        if not spec.case_types:
            return []
        incoming_fields = {field.name for field in spec.case_fields.values()}
        incoming_tables = {table.name for table in spec.tables.values()}
        incoming_refs = {
            response_action.ref for response_action in spec.response_actions.values()
        }
        # Rows the commit renames: their workspace ref is gone after the pull
        renamed: set[uuid.UUID] = set()
        for action_source_id, response_action in spec.response_actions.items():
            if response_action.ref is None:
                continue
            local_id = await _RESPONSE_ACTION_MAPPINGS.local_id_for_source_id(
                workspace_service, action_source_id
            )
            if local_id is None and not action_source_id.startswith(
                CONTENT_PACK_SOURCE_ID_PREFIX
            ):
                try:
                    local_id = await _local_response_action_id(
                        workspace_service, uuid.UUID(action_source_id)
                    )
                except ValueError:
                    local_id = None
            if local_id is not None:
                renamed.add(local_id)
        local_fields = {
            field.id
            for field in await CaseFieldsService(
                session=workspace_service.session, role=workspace_service.role
            ).list_field_definitions()
            if not field.reserved
        }
        local_tables = set(
            await workspace_service.session.scalars(
                select(Table.name).where(
                    Table.workspace_id == workspace_service.workspace_id
                )
            )
        )
        diagnostics: list[PullDiagnostic] = []
        for source_id, case_type in sorted(spec.case_types.items()):
            definition = case_type.definition()
            missing = [
                *(
                    f"case field {name!r}"
                    for name in definition.fields
                    if name not in incoming_fields and name not in local_fields
                ),
                *(
                    f"table {name!r}"
                    for name in definition.tables
                    if name not in incoming_tables and name not in local_tables
                ),
            ]
            for action in sorted(definition.response_actions(), key=str):
                if str(action) in spec.response_actions or action in incoming_refs:
                    continue
                local_id = await _local_response_action_id(workspace_service, action)
                if local_id is not None and not (
                    isinstance(action, str) and local_id in renamed
                ):
                    continue
                missing.append(f"response action {str(action)!r}")
            if not missing:
                continue
            diagnostics.append(
                PullDiagnostic(
                    workflow_path=self.path_in(paths, source_id),
                    workflow_title=case_type.ref,
                    error_type="dependency",
                    message=(
                        f"Case type references {', '.join(missing)} found in "
                        "neither this commit nor the workspace"
                    ),
                    details={"code": "case_type_reference_not_found"},
                )
            )
        return diagnostics

    async def import_specs(
        self,
        workspace_service: SyncMappingService,
        workspace_spec: WorkspaceSpec,
    ) -> list[ImportedResource]:
        """Reconcile case type specs. Runs after response actions are imported."""
        if not workspace_spec.case_types:
            return []
        session = workspace_service.session
        service = CaseTypesService(session, role=workspace_service.role)
        imported: list[ImportedResource] = []
        for source_id, spec in sorted(workspace_spec.case_types.items()):
            local_actions: dict[uuid.UUID | str, uuid.UUID | str] = {}
            for action in spec.definition().response_actions():
                local_id = await _local_response_action_id(workspace_service, action)
                if local_id is None:
                    raise TracecatValidationError(
                        f"Case type {spec.ref!r} references response action "
                        f"{str(action)!r}, which does not exist in this workspace"
                    )
                local_actions[action] = local_id
            definition = spec.definition().with_response_actions(local_actions)
            mapped = await self._row_by_source_id(
                workspace_service,
                source_id=source_id,
                model=CaseType,
            ) or await session.scalar(
                # The id a first push mints, before any mapping exists
                select(CaseType).where(
                    CaseType.workspace_id == workspace_service.workspace_id,
                    CaseType.id == uuid.UUID(source_id),
                )
            )
            if mapped is not None and mapped.ref != spec.ref:
                raise TracecatValidationError(
                    f"Case type {mapped.ref!r} cannot change its ref to {spec.ref!r}: "
                    "a case type's ref does not change"
                )
            existing_id = await session.scalar(
                select(CaseType.id).where(
                    CaseType.workspace_id == workspace_service.workspace_id,
                    CaseType.ref == spec.ref,
                )
            )
            if existing_id is None:
                pinned = await service.add_case_type(
                    CaseTypeCreate(
                        ref=spec.ref,
                        name=spec.name,
                        description=spec.description,
                        icon=spec.icon,
                        icon_color=spec.icon_color,
                        definition=definition,
                    )
                )
            else:
                pinned = await service.change_case_type(
                    spec.ref,
                    CaseTypeUpdate(
                        name=spec.name,
                        description=spec.description,
                        icon=spec.icon,
                        icon_color=spec.icon_color,
                        definition=definition,
                    ),
                )
            imported.append(self.imported_resource(source_id, pinned.case_type.id))
        return imported


async def _local_response_action_id(
    workspace_service: SyncMappingService, name: uuid.UUID | str
) -> uuid.UUID | None:
    """Resolve the ref or Git source id a file names to a row in the workspace.

    A source id falls back to the row whose own id it is: the id a first push
    mints, before any mapping exists.
    """
    if isinstance(name, str):
        if name.startswith(CONTENT_PACK_SOURCE_ID_PREFIX):
            if local_id := await _RESPONSE_ACTION_MAPPINGS.local_id_for_source_id(
                workspace_service, name
            ):
                return local_id
            try:
                name = uuid.UUID(name)
            except ValueError:
                return None
            return await workspace_service.session.scalar(
                select(ResponseAction.id).where(
                    ResponseAction.workspace_id == workspace_service.workspace_id,
                    ResponseAction.id == name,
                )
            )
        return await workspace_service.session.scalar(
            select(ResponseAction.id).where(
                ResponseAction.workspace_id == workspace_service.workspace_id,
                ResponseAction.ref == name,
            )
        )
    if local_id := await _RESPONSE_ACTION_MAPPINGS.local_id_for_source_id(
        workspace_service, str(name)
    ):
        return local_id
    return await workspace_service.session.scalar(
        select(ResponseAction.id).where(
            ResponseAction.workspace_id == workspace_service.workspace_id,
            ResponseAction.id == name,
        )
    )
