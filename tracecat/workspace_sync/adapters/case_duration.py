"""Case duration definition resource adapter."""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.durations.conversion import (
    convert_written_anchors,
    ensure_anchors_compatible,
)
from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationChangeAnchor,
)
from tracecat.cases.durations.storage import (
    anchor_columns,
    event_anchor_from_columns,
    read_anchors,
)
from tracecat.db.models import CaseDurationDefinition
from tracecat.exceptions import TracecatValidationError
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.adapters.base import (
    FlatManifestAdapter,
    ImportedResource,
    NameSwapPlan,
    ProjectedResource,
    ResourceProjection,
    SyncMappingService,
)
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    CASE_DURATION_ROOT,
    CaseDurationAnchorSpec,
    CaseDurationAnchorSpecVariant,
    CaseDurationResourceSpec,
    WorkspaceSpec,
)


def _anchor_spec(anchor: CaseDurationAnchor) -> CaseDurationAnchorSpecVariant:
    """An anchor as a spec. Event anchors keep their stored filters and
    timestamp path, so legacy ones export unchanged."""
    if isinstance(anchor, CaseDurationChangeAnchor):
        return anchor
    return CaseDurationAnchorSpec(
        event=anchor.event_type,
        selection=anchor.selection,
        timestamp_path=anchor._timestamp_path,
        field_filters=anchor._legacy_field_filters,
    )


def _spec_anchor(spec: CaseDurationAnchorSpecVariant) -> CaseDurationAnchor:
    if isinstance(spec, CaseDurationChangeAnchor):
        return spec
    return event_anchor_from_columns(
        spec.event,
        timestamp_path=spec.timestamp_path,
        field_filters=spec.field_filters,
        selection=spec.selection,
    )


def _duration_spec(
    source_id: str,
    name: str,
    description: str | None,
    start: CaseDurationAnchor,
    end: CaseDurationAnchor,
) -> CaseDurationResourceSpec:
    """A duration as a spec. Only a change anchor needs version 2."""
    has_change_anchor = isinstance(start, CaseDurationChangeAnchor) or isinstance(
        end, CaseDurationChangeAnchor
    )
    return CaseDurationResourceSpec(
        version=2 if has_change_anchor else 1,
        id=source_id,
        name=name,
        description=description,
        start=_anchor_spec(start),
        end=_anchor_spec(end),
    )


async def _anchors_to_store(
    session: AsyncSession, workspace_id: uuid.UUID, spec: CaseDurationResourceSpec
) -> tuple[CaseDurationAnchor, CaseDurationAnchor]:
    """A spec's anchors as importing it stores them: value-change event
    anchors converted to change anchors once the move is done, as the API
    does.

    Raises:
        TracecatValidationError: If a change anchor is paired with a legacy
            event anchor.
    """
    start, end = await convert_written_anchors(
        session, workspace_id, _spec_anchor(spec.start), _spec_anchor(spec.end)
    )
    ensure_anchors_compatible(start, end)
    return start, end


class CaseDurationAdapter(FlatManifestAdapter):
    """Sync adapter for case duration definitions and their start/end anchors."""

    resource_type = SyncResourceType.CASE_DURATION
    spec_attr = "case_durations"
    model = CaseDurationResourceSpec
    read_scope = "case:read"
    create_scope = "case:create"
    update_scope = "case:update"
    required_entitlements = frozenset({Entitlement.CASE_ADDONS})
    root = CASE_DURATION_ROOT
    import_identity_attrs = ("name",)
    import_identity_noun = "name"

    async def project(
        self, workspace_service: SyncMappingService
    ) -> ResourceProjection:
        """Project case duration definitions, with their anchors, into specs."""
        stmt = (
            select(CaseDurationDefinition)
            .where(
                CaseDurationDefinition.workspace_id == workspace_service.workspace_id
            )
            .order_by(
                CaseDurationDefinition.name.asc(), CaseDurationDefinition.id.asc()
            )
        )
        durations = list(
            (await workspace_service.session.execute(stmt)).scalars().all()
        )
        assigner = await self.source_id_assigner(workspace_service)
        specs: dict[str, BaseModel] = {}
        resources: list[ProjectedResource] = []
        for duration in durations:
            source_id = assigner.assign(duration.id, duration.name)
            start, end = read_anchors(duration)
            specs[source_id] = _duration_spec(
                source_id, duration.name, duration.description, start, end
            )
            resources.append(self.projected_resource(source_id, duration.id))
        return ResourceProjection(specs=specs, resources=resources)

    async def normalize_for_pull(
        self,
        workspace_service: SyncMappingService,
        specs: Mapping[str, BaseModel],
    ) -> dict[str, BaseModel]:
        """The specs as importing them would store them, for pull diffs.

        A version 1 file whose anchors import as change anchors then doesn't
        show as changed. A spec the import would reject is left as it is.
        """
        normalized: dict[str, BaseModel] = {}
        for source_id, spec in specs.items():
            if not isinstance(spec, CaseDurationResourceSpec):
                normalized[source_id] = spec
                continue
            try:
                start, end = await _anchors_to_store(
                    workspace_service.session, workspace_service.workspace_id, spec
                )
            except TracecatValidationError:
                normalized[source_id] = spec
                continue
            normalized[source_id] = _duration_spec(
                spec.id, spec.name, spec.description, start, end
            )
        return normalized

    async def import_specs(
        self,
        workspace_service: SyncMappingService,
        workspace_spec: WorkspaceSpec,
    ) -> list[ImportedResource]:
        """Reconcile duration specs, creating or updating each definition."""
        durations = workspace_spec.case_durations
        swap = await self.plan_name_swap(
            workspace_service,
            targets={source_id: spec.name for source_id, spec in durations.items()},
            model=CaseDurationDefinition,  # ty: ignore[invalid-argument-type]
            name_column=CaseDurationDefinition.name,
            noun="name",
            kind_label="Case duration",
            owner_label="duration",
        )
        imported: list[ImportedResource] = []
        # Sort for deterministic ordering so import results are reproducible.
        for source_id, spec in sorted(durations.items()):
            # Find the row this spec maps to, or None if it should be created.
            duration = await self._duration_for_import(
                workspace_service,
                source_id=source_id,
                spec=spec,
                swap=swap,
            )
            start, end = await _anchors_to_store(
                workspace_service.session, workspace_service.workspace_id, spec
            )
            # Build the column values once; reused by both the create and update paths.
            attrs = {
                "name": spec.name,
                "description": spec.description,
                **anchor_columns(start, "start"),
                **anchor_columns(end, "end"),
            }
            if duration is None:
                # No existing match: construct a new definition in this workspace.
                duration = CaseDurationDefinition(
                    workspace_id=workspace_service.workspace_id,
                    **attrs,
                )
            else:
                # Existing match: overwrite each field in place to reconcile it.
                for key, value in attrs.items():
                    setattr(duration, key, value)
            workspace_service.session.add(duration)
            # Flush per duration so duration.id is populated before we record it.
            await workspace_service.session.flush()
            imported.append(self.imported_resource(source_id, duration.id))

        return imported

    async def _duration_for_import(
        self,
        workspace_service: SyncMappingService,
        *,
        source_id: str,
        spec: CaseDurationResourceSpec,
        swap: NameSwapPlan[CaseDurationDefinition],  # ty: ignore[invalid-type-arguments]
    ) -> CaseDurationDefinition | None:
        """Resolve the existing duration a spec maps to, by source id then name.

        When matched by source id, verifies ``spec``'s name is still free before
        reusing the row. Returns ``None`` when no existing duration matches.
        """
        # Prefer the sync-mapping match: it identifies the row even if renamed.
        duration = swap.mapped_by_source_id.get(source_id) or (
            await self._duration_by_source_id(
                workspace_service,
                source_id=source_id,
            )
        )
        if duration is not None:
            # Guard against a name collision with a different row before reusing it.
            await swap.ensure_available(
                workspace_service,
                source_id=source_id,
                name=spec.name,
                row_id=duration.id,
            )
            return duration

        # No mapping yet: fall back to adopting any existing row with the same name.
        return await workspace_service.session.scalar(
            select(CaseDurationDefinition).where(
                CaseDurationDefinition.workspace_id == workspace_service.workspace_id,
                CaseDurationDefinition.name == spec.name,
            )
        )

    async def _duration_by_source_id(
        self,
        workspace_service: SyncMappingService,
        *,
        source_id: str,
    ) -> CaseDurationDefinition | None:
        """Load the duration mapped to ``source_id`` via the sync mapping, if any."""
        return await self._row_by_source_id(
            workspace_service,
            source_id=source_id,
            model=CaseDurationDefinition,  # ty: ignore[invalid-argument-type]
        )
