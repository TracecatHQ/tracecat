"""Case duration definition resource adapter."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.durations.conversion import (
    convert_stored_definition,
    ensure_anchors_compatible,
)
from tracecat.cases.durations.schemas import CaseDurationChangeAnchor
from tracecat.cases.durations.storage import AnchorSide, anchor_columns, read_anchors
from tracecat.db.models import CaseDurationDefinition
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


def _anchor_spec(
    duration: CaseDurationDefinition, side: AnchorSide
) -> CaseDurationAnchorSpecVariant:
    """One side's anchor as a spec: a change anchor, or the raw event columns.

    Event anchors are written from their columns as stored, so legacy filters
    and timestamp paths export unchanged.
    """
    anchor = read_anchors(duration)[0 if side == "start" else 1]
    if isinstance(anchor, CaseDurationChangeAnchor):
        return anchor
    if side == "start":
        timestamp_path = duration.start_timestamp_path
        field_filters = duration.start_field_filters
    else:
        timestamp_path = duration.end_timestamp_path
        field_filters = duration.end_field_filters
    return CaseDurationAnchorSpec(
        event=anchor.event_type,
        selection=anchor.selection,
        timestamp_path=timestamp_path,
        field_filters=field_filters,
    )


def _anchor_columns(
    anchor: CaseDurationAnchorSpecVariant, side: AnchorSide
) -> dict[str, Any]:
    """Column values for one side's anchor spec; event specs go in as given."""
    if isinstance(anchor, CaseDurationChangeAnchor):
        return anchor_columns(anchor, side)
    return {
        f"{side}_event_type": anchor.event,
        f"{side}_selection": anchor.selection,
        f"{side}_timestamp_path": anchor.timestamp_path,
        f"{side}_field_filters": anchor.field_filters,
        f"{side}_anchor": None,
    }


def _spec_from_row(
    duration: CaseDurationDefinition, source_id: str
) -> CaseDurationResourceSpec:
    """A stored definition as a spec. Only a change anchor needs version 2."""
    start = _anchor_spec(duration, "start")
    end = _anchor_spec(duration, "end")
    has_change_anchor = isinstance(start, CaseDurationChangeAnchor) or isinstance(
        end, CaseDurationChangeAnchor
    )
    return CaseDurationResourceSpec(
        version=2 if has_change_anchor else 1,
        id=source_id,
        name=duration.name,
        description=duration.description,
        start=start,
        end=end,
    )


def _row_attrs(spec: CaseDurationResourceSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        **_anchor_columns(spec.start, "start"),
        **_anchor_columns(spec.end, "end"),
    }


async def normalize_duration_specs(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    specs: Mapping[str, CaseDurationResourceSpec],
) -> dict[str, CaseDurationResourceSpec]:
    """The specs as importing them would store them: value-change event
    anchors converted to change anchors, as version 2.

    A pull preview compares these with the workspace, so a version 1 file
    whose anchors were converted on import doesn't diff as changed.
    """
    normalized: dict[str, CaseDurationResourceSpec] = {}
    for source_id, spec in specs.items():
        row = CaseDurationDefinition(workspace_id=workspace_id, **_row_attrs(spec))
        await convert_stored_definition(session, row)
        normalized[source_id] = _spec_from_row(row, spec.id)
    return normalized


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
            specs[source_id] = _spec_from_row(duration, source_id)
            resources.append(self.projected_resource(source_id, duration.id))
        return ResourceProjection(specs=specs, resources=resources)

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
            # Build the column values once; reused by both the create and update paths.
            attrs = _row_attrs(spec)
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
            # Version 1 specs name value changes as event anchors; store them
            # as change anchors, as the API does.
            await convert_stored_definition(workspace_service.session, duration)
            ensure_anchors_compatible(*read_anchors(duration))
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
