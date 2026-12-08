"""Case duration definition resource adapter."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import select

from tracecat.cases.durations.schemas import (
    CaseDurationChangeAnchor,
    change_anchor_from_storage,
    change_anchor_to_storage,
)
from tracecat.cases.durations.service import CaseDurationDefinitionService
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
    duration: CaseDurationDefinition, side: Literal["start", "end"]
) -> CaseDurationAnchorSpecVariant:
    """One side's anchor as a spec: a change anchor, or the event columns."""
    if side == "start":
        if duration.start_anchor is not None:
            return change_anchor_from_storage(duration.start_anchor)
        event_type = duration.start_event_type
        selection = duration.start_selection
        timestamp_path = duration.start_timestamp_path
        field_filters = duration.start_field_filters
    else:
        if duration.end_anchor is not None:
            return change_anchor_from_storage(duration.end_anchor)
        event_type = duration.end_event_type
        selection = duration.end_selection
        timestamp_path = duration.end_timestamp_path
        field_filters = duration.end_field_filters
    if event_type is None:
        raise ValueError(
            f"Case duration {duration.id} has no {side} event type or change anchor"
        )
    return CaseDurationAnchorSpec(
        event=event_type,
        selection=selection,
        timestamp_path=timestamp_path,
        field_filters=field_filters,
    )


def _anchor_columns(
    anchor: CaseDurationAnchorSpecVariant, side: Literal["start", "end"]
) -> dict[str, Any]:
    """Column values for one side's anchor spec (see ``CaseDurationDefinition``)."""
    if isinstance(anchor, CaseDurationChangeAnchor):
        return {
            f"{side}_event_type": None,
            f"{side}_selection": anchor.selection,
            f"{side}_timestamp_path": "created_at",
            f"{side}_field_filters": {},
            f"{side}_anchor": change_anchor_to_storage(anchor),
        }
    return {
        f"{side}_event_type": anchor.event,
        f"{side}_selection": anchor.selection,
        f"{side}_timestamp_path": anchor.timestamp_path,
        f"{side}_field_filters": anchor.field_filters,
        f"{side}_anchor": None,
    }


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
            # Each duration carries both its start and end anchors as nested
            # specs. Only a duration with a change anchor needs version 2.
            start = _anchor_spec(duration, "start")
            end = _anchor_spec(duration, "end")
            has_change_anchor = isinstance(
                start, CaseDurationChangeAnchor
            ) or isinstance(end, CaseDurationChangeAnchor)
            specs[source_id] = CaseDurationResourceSpec(
                version=2 if has_change_anchor else 1,
                id=source_id,
                name=duration.name,
                description=duration.description,
                start=start,
                end=end,
            )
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
        definitions = CaseDurationDefinitionService(
            workspace_service.session, role=workspace_service.role
        )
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
            attrs = {
                "name": spec.name,
                "description": spec.description,
                **_anchor_columns(spec.start, "start"),
                **_anchor_columns(spec.end, "end"),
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
            # Version 1 specs name value changes as event anchors; store them
            # as change anchors, as the API does.
            await definitions.convert_stored_anchors(duration)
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
