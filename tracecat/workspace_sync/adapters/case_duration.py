"""Case duration definition resource adapter."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from pydantic import BaseModel
from sqlalchemy import select

from tracecat.cases.change_fields import DropdownField, TagField, parse_change_field
from tracecat.cases.durations.conversion import (
    anchors_to_store,
    apply_anchor_write,
    move_state,
    move_state_for_write,
)
from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationChangeAnchor,
    CaseDurationEventAnchor,
    ChangeValue,
)
from tracecat.cases.durations.storage import (
    StoredAnchorPair,
    read_stored_anchors,
)
from tracecat.cases.durations.sync_queue import (
    enqueue_workspace_case_duration_backfill_after_commit,
)
from tracecat.cases.durations.types import MoveState
from tracecat.db.models import (
    CaseDropdownDefinition,
    CaseDropdownOption,
    CaseDurationDefinition,
    CaseTag,
)
from tracecat.exceptions import TracecatValidationError
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.adapters.base import (
    FlatManifestAdapter,
    ImportedResource,
    NameSwapPlan,
    ProjectedResource,
    ResourceAdapter,
    ResourceProjection,
    SyncMappingService,
)
from tracecat.workspace_sync.adapters.case_dropdown import CaseDropdownAdapter
from tracecat.workspace_sync.adapters.case_tag import CaseTagAdapter
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    CASE_DURATION_ROOT,
    CaseDurationAnchorSpec,
    CaseDurationAnchorSpecVariant,
    CaseDurationChangeAnchorSpec,
    CaseDurationResourceSpec,
    WorkspaceSpec,
)


@dataclass(frozen=True, slots=True)
class _WorkspaceRefs:
    """A workspace's tags, dropdowns and dropdown options, by ID and by the
    name Git files give them.

    Change anchors name tags and dropdowns by ID, which differs between
    workspaces. Git specs name each tag and dropdown by the source ID its
    own file has: the sync mapping's, else one minted from its ref. A local
    rename changes the ref but not the mapping, and a dropdown's ref need not
    be a valid source ID, so the two can differ. Options keep their refs, as
    the dropdown's file lists them. Option IDs are strings, as change lines
    store them.
    """

    tag_source_ids: Mapping[uuid.UUID, str]
    """Each tag's source ID, as the tag's own file has it, by tag ID."""
    tag_ids: Mapping[str, uuid.UUID]
    """Each tag's ID by mapped source ID, else by ref."""
    dropdown_source_ids: Mapping[uuid.UUID, str]
    """Each dropdown's source ID, as the dropdown's own file has it, by ID."""
    dropdown_ids: Mapping[str, uuid.UUID]
    """Each dropdown's ID by mapped source ID, else by ref."""
    option_refs: Mapping[uuid.UUID, Mapping[str, str]]
    """Per dropdown ID, each option's ref by option ID."""
    option_ids: Mapping[uuid.UUID, Mapping[str, str]]
    """Per dropdown ID, each option's ID by option ref."""


_CASE_TAG_ADAPTER = CaseTagAdapter()
_CASE_DROPDOWN_ADAPTER = CaseDropdownAdapter()


async def _names(
    adapter: ResourceAdapter,
    workspace_service: SyncMappingService,
    rows: Sequence[tuple[uuid.UUID, str]],
) -> tuple[dict[uuid.UUID, str], dict[str, uuid.UUID]]:
    """Tags' or dropdowns' source IDs by ID, and IDs by name in a Git file.

    Args:
        adapter: The tag or dropdown adapter, whose source ID assignment
            names each row's own file.
        workspace_service: Workspace-scoped sync service.
        rows: Each row's ID and ref, in the order the adapter's ``project``
            assigns source IDs (ref, then ID), so a minted ID's ``-2``
            suffix lands on the same row.

    Returns:
        Each row's source ID by row ID, for export, and each row's ID by
        mapped source ID, else by ref, as the adapter's import resolves a
        spec, for import.
    """
    assigner = await adapter.source_id_assigner(workspace_service)
    source_ids = {row_id: assigner.assign(row_id, ref) for row_id, ref in rows}
    row_ids = {ref: row_id for row_id, ref in rows}
    # A mapping names its row even after a rename, so it wins over a ref.
    row_ids.update(
        {
            source_id: local_id
            for local_id, source_id in assigner.mapped.items()
            if local_id in source_ids
        }
    )
    return source_ids, row_ids


async def _load_refs(workspace_service: SyncMappingService) -> _WorkspaceRefs:
    session = workspace_service.session
    workspace_id = workspace_service.workspace_id
    # Column queries read the database, not loaded objects: a pull that
    # adds or deletes dropdown options in this session leaves already loaded
    # ``options`` collections stale, which a selectinload would not refresh.
    tags = (
        (
            await session.execute(
                select(CaseTag.id, CaseTag.ref)
                .where(CaseTag.workspace_id == workspace_id)
                .order_by(CaseTag.ref.asc(), CaseTag.id.asc())
            )
        )
        .tuples()
        .all()
    )
    tag_source_ids, tag_ids = await _names(_CASE_TAG_ADAPTER, workspace_service, tags)
    dropdowns = (
        (
            await session.execute(
                select(CaseDropdownDefinition.id, CaseDropdownDefinition.ref)
                .where(CaseDropdownDefinition.workspace_id == workspace_id)
                .order_by(
                    CaseDropdownDefinition.ref.asc(), CaseDropdownDefinition.id.asc()
                )
            )
        )
        .tuples()
        .all()
    )
    dropdown_source_ids, dropdown_ids = await _names(
        _CASE_DROPDOWN_ADAPTER, workspace_service, dropdowns
    )
    options = (
        await session.execute(
            select(
                CaseDropdownOption.definition_id,
                CaseDropdownOption.id,
                CaseDropdownOption.ref,
            )
            .join(
                CaseDropdownDefinition,
                CaseDropdownOption.definition_id == CaseDropdownDefinition.id,
            )
            .where(CaseDropdownDefinition.workspace_id == workspace_id)
        )
    ).tuples()
    option_refs: dict[uuid.UUID, dict[str, str]] = {}
    for definition_id, option_id, option_ref in options:
        option_refs.setdefault(definition_id, {})[str(option_id)] = option_ref
    return _WorkspaceRefs(
        tag_source_ids=tag_source_ids,
        tag_ids=tag_ids,
        dropdown_source_ids=dropdown_source_ids,
        dropdown_ids=dropdown_ids,
        option_refs=option_refs,
        option_ids={
            dropdown_id: {ref: option_id for option_id, ref in refs.items()}
            for dropdown_id, refs in option_refs.items()
        },
    )


def _portable_change_anchor(
    anchor: CaseDurationChangeAnchor, refs: _WorkspaceRefs
) -> CaseDurationChangeAnchorSpec:
    """A change anchor as a spec, naming tags and dropdowns by the source ID
    their own files have, and options by ref.

    An ID the workspace no longer has (a deleted tag, say) is written as it
    is; importing it then fails, rather than storing an anchor on a tag that
    doesn't exist.
    """
    field = anchor.field
    from_values = anchor.from_values
    to_values = anchor.to_values
    match parse_change_field(anchor.field):
        case TagField(tag_id) if (
            source_id := refs.tag_source_ids.get(tag_id)
        ) is not None:
            field = f"tag:{source_id}"
        case DropdownField(definition_id) if (
            source_id := refs.dropdown_source_ids.get(definition_id)
        ) is not None:
            field = f"dropdown:{source_id}"
            option_refs = refs.option_refs.get(definition_id, {})
            from_values = _option_refs(from_values, option_refs)
            to_values = _option_refs(to_values, option_refs)
        case _:
            pass
    return CaseDurationChangeAnchorSpec.model_validate(
        {
            **anchor.model_dump(),
            "field": field,
            "from_values": from_values,
            "to_values": to_values,
        }
    )


def _local_change_anchor(
    spec: CaseDurationChangeAnchorSpec, refs: _WorkspaceRefs, *, duration_name: str
) -> CaseDurationChangeAnchor:
    """A spec's change anchor with this workspace's tag, dropdown and option
    IDs. A tag or dropdown is resolved as its own import resolves it: by
    sync mapping, else by ref.

    Raises:
        TracecatValidationError: If the tag, dropdown or an option it names
            doesn't exist in this workspace.
    """
    kind, _, name = spec.field.partition(":")
    field = spec.field
    from_values = spec.from_values
    to_values = spec.to_values
    if kind == "tag":
        if (tag_id := refs.tag_ids.get(name)) is None:
            raise TracecatValidationError(
                f"Case duration {duration_name!r} names tag {name!r}, which "
                "doesn't exist in this workspace"
            )
        field = f"tag:{tag_id}"
    elif kind == "dropdown":
        if (definition_id := refs.dropdown_ids.get(name)) is None:
            raise TracecatValidationError(
                f"Case duration {duration_name!r} names dropdown {name!r}, which "
                "doesn't exist in this workspace"
            )
        field = f"dropdown:{definition_id}"
        option_ids = refs.option_ids.get(definition_id, {})
        from_values = _option_ids(
            from_values, option_ids, duration_name=duration_name, dropdown_name=name
        )
        to_values = _option_ids(
            to_values, option_ids, duration_name=duration_name, dropdown_name=name
        )
    return CaseDurationChangeAnchor.model_validate(
        {
            **spec.model_dump(),
            "field": field,
            "from_values": from_values,
            "to_values": to_values,
        }
    )


def _option_refs(
    values: Sequence[ChangeValue] | None, option_refs: Mapping[str, str]
) -> list[ChangeValue] | None:
    """A dropdown anchor's option IDs as refs, for export. None (no option)
    stays None, and an ID with no ref is written as it is."""
    if values is None:
        return None
    return [
        option_refs.get(value, value) if isinstance(value, str) else value
        for value in values
    ]


def _option_ids(
    values: Sequence[ChangeValue] | None,
    option_ids: Mapping[str, str],
    *,
    duration_name: str,
    dropdown_name: str,
) -> list[ChangeValue] | None:
    """A dropdown anchor's option refs as this workspace's option IDs, for
    import. None (no option) stays None.

    Raises:
        TracecatValidationError: If an option doesn't exist in this
            workspace.
    """
    if values is None:
        return None
    mapped: list[ChangeValue] = []
    for value in values:
        if value is None:
            mapped.append(None)
        elif isinstance(value, str) and value in option_ids:
            mapped.append(option_ids[value])
        else:
            raise TracecatValidationError(
                f"Case duration {duration_name!r} names option {value!r} "
                f"of dropdown {dropdown_name!r}, which doesn't exist in this "
                "workspace"
            )
    return mapped


def _anchor_spec(
    anchor: CaseDurationAnchor, refs: _WorkspaceRefs
) -> CaseDurationAnchorSpecVariant:
    """An anchor as a spec. Event anchors keep their stored filters and
    timestamp path, so legacy ones export unchanged."""
    if isinstance(anchor, CaseDurationChangeAnchor):
        return _portable_change_anchor(anchor, refs)
    return CaseDurationAnchorSpec(
        event=anchor.event_type,
        selection=anchor.selection,
        timestamp_path=anchor.timestamp_path,
        field_filters=anchor.stored_field_filters,
    )


def _spec_anchor(
    spec: CaseDurationAnchorSpecVariant, refs: _WorkspaceRefs, *, duration_name: str
) -> CaseDurationAnchor:
    """A spec's anchor in this workspace.

    Raises:
        TracecatValidationError: If a change anchor names a tag, dropdown or
            option this workspace doesn't have.
    """
    if isinstance(spec, CaseDurationChangeAnchorSpec):
        return _local_change_anchor(spec, refs, duration_name=duration_name)
    return CaseDurationEventAnchor.from_stored(
        spec.event,
        timestamp_path=spec.timestamp_path,
        field_filters=spec.field_filters,
        selection=spec.selection,
    )


def _duration_spec(
    source_id: str,
    name: str,
    description: str | None,
    anchors: StoredAnchorPair,
    refs: _WorkspaceRefs,
) -> CaseDurationResourceSpec:
    """A duration as a spec, with its anchors as definitions show them.

    Only a change anchor built as one needs version 2: a converted side is
    shown as its event anchor, so a duration from before change anchors
    keeps its version 1 file, which older Tracecat versions read.
    """
    start = anchors.start.shown
    end = anchors.end.shown
    has_change_anchor = isinstance(start, CaseDurationChangeAnchor) or isinstance(
        end, CaseDurationChangeAnchor
    )
    return CaseDurationResourceSpec(
        version=2 if has_change_anchor else 1,
        id=source_id,
        name=name,
        description=description,
        start=_anchor_spec(start, refs),
        end=_anchor_spec(end, refs),
    )


def _spec_anchors(
    spec: CaseDurationResourceSpec, refs: _WorkspaceRefs
) -> tuple[CaseDurationAnchor, CaseDurationAnchor]:
    """A spec's start and end anchors in this workspace.

    Raises:
        TracecatValidationError: If a change anchor names a tag, dropdown or
            option this workspace doesn't have.
    """
    return (
        _spec_anchor(spec.start, refs, duration_name=spec.name),
        _spec_anchor(spec.end, refs, duration_name=spec.name),
    )


class CaseDurationAdapter(FlatManifestAdapter):
    """Sync adapter for case duration definitions and their start/end anchors.

    Tags and dropdowns are imported first (see the registry's import order),
    so a duration's change anchor can name ones the same pull creates.
    """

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
        refs = await _load_refs(workspace_service)
        assigner = await self.source_id_assigner(workspace_service)
        specs: dict[str, BaseModel] = {}
        resources: list[ProjectedResource] = []
        for duration in durations:
            source_id = assigner.assign(duration.id, duration.name)
            specs[source_id] = _duration_spec(
                source_id,
                duration.name,
                duration.description,
                read_stored_anchors(duration),
                refs,
            )
            resources.append(self.projected_resource(source_id, duration.id))
        return ResourceProjection(specs=specs, resources=resources)

    async def normalize_for_pull(
        self,
        workspace_service: SyncMappingService,
        specs: Mapping[str, BaseModel],
    ) -> dict[str, BaseModel]:
        """The specs as importing them would store them, and exporting would
        write them back, for pull diffs.

        Each spec is stored over the definition the import would update, as
        the import stores it: a side the spec names as it is exported, such
        as a built change anchor's placeholder in an older version's file,
        stays as it is stored. A spec the import would reject, over a
        definition that can't be read, or that names a tag or dropdown the
        pull itself creates, is left as it is.
        """
        session = workspace_service.session
        duration_specs = {
            source_id: spec
            for source_id, spec in specs.items()
            if isinstance(spec, CaseDurationResourceSpec)
        }
        if not duration_specs:
            return dict(specs)
        # The workspace's refs, as ``project`` reads them: a stored change
        # anchor can name a tag or dropdown no spec does.
        refs = await _load_refs(workspace_service)
        # A preview writes nothing, so it reads the setting without the
        # move's lock.
        move = await move_state(session)
        # The definition each spec would update: the row its sync mapping
        # names, else the row with its name, as the import resolves it.
        local_ids = await self.local_ids_by_source_id(workspace_service, duration_specs)
        # The import renames mapped rows whose names change before it matches
        # by name, so a row mapped to another incoming source ID is never
        # matched by its current name.
        claimed_ids = set(local_ids.values())
        durations = (
            await session.scalars(
                select(CaseDurationDefinition).where(
                    CaseDurationDefinition.workspace_id
                    == workspace_service.workspace_id
                )
            )
        ).all()
        durations_by_id = {duration.id: duration for duration in durations}
        durations_by_name = {duration.name: duration for duration in durations}
        normalized: dict[str, BaseModel] = dict(specs)
        for source_id, spec in duration_specs.items():
            local_id = local_ids.get(source_id)
            duration = durations_by_id.get(local_id) if local_id is not None else None
            if duration is None:
                by_name = durations_by_name.get(spec.name)
                if by_name is not None and by_name.id not in claimed_ids:
                    duration = by_name
            try:
                existing = (
                    read_stored_anchors(duration) if duration is not None else None
                )
                start, end = _spec_anchors(spec, refs)
                stored = anchors_to_store(start, end, move=move, existing=existing)
            except TracecatValidationError:
                # Includes ``UnreadableDurationDefinitionError``: the import
                # would reject this spec, so it is left as it is.
                continue
            normalized[source_id] = _duration_spec(
                spec.id, spec.name, spec.description, stored, refs
            )
        return normalized

    async def import_specs(
        self,
        workspace_service: SyncMappingService,
        workspace_spec: WorkspaceSpec,
    ) -> list[ImportedResource]:
        """Reconcile duration specs, creating or updating each definition.

        Raises:
            TracecatValidationError: If a duration's change anchor names a
                tag, dropdown or option this workspace doesn't have, or is
                given before the move to change anchors is done, or if a
                definition it updates can't be read
                (``UnreadableDurationDefinitionError``): importing over it
                would lose it, so the pull stops instead.
        """
        durations = workspace_spec.case_durations
        session = workspace_service.session
        # Before any rename or row write: before the move is done this waits
        # on the move's advisory lock, and a row this transaction has already
        # updated would be locked against the move's SELECT ... FOR UPDATE,
        # which waits on this transaction in turn (a deadlock).
        move = await move_state_for_write(session)
        swap = await self.plan_name_swap(
            workspace_service,
            targets={source_id: spec.name for source_id, spec in durations.items()},
            model=CaseDurationDefinition,  # ty: ignore[invalid-argument-type]
            name_column=CaseDurationDefinition.name,
            noun="name",
            kind_label="Case duration",
            owner_label="duration",
        )
        # Tags and dropdowns this pull created are already flushed.
        refs = await _load_refs(workspace_service)
        imported: list[ImportedResource] = []
        requires_backfill = False
        # Sort for deterministic ordering so import results are reproducible.
        for source_id, spec in sorted(durations.items()):
            # Find the row this spec maps to, or None if it should be created.
            duration = await self._duration_for_import(
                workspace_service,
                source_id=source_id,
                spec=spec,
                swap=swap,
            )
            if duration is None:
                # No existing match: construct a new definition in this workspace.
                requires_backfill = True
                duration = self._new_duration(
                    workspace_service.workspace_id, spec, refs, move=move
                )
            elif self._update_duration(duration, spec, refs, move=move):
                requires_backfill = True
            session.add(duration)
            # Flush per duration so duration.id is populated before we record it.
            await session.flush()
            imported.append(self.imported_resource(source_id, duration.id))

        if requires_backfill:
            # Kept for rollback compatibility; removed in the contract
            # release: a rolled-back API reads the stored durations.
            enqueue_workspace_case_duration_backfill_after_commit(
                session,
                workspace_id=workspace_service.workspace_id,
                reason="duration_definition_updated",
            )
        return imported

    @staticmethod
    def _new_duration(
        workspace_id: uuid.UUID,
        spec: CaseDurationResourceSpec,
        refs: _WorkspaceRefs,
        *,
        move: MoveState,
    ) -> CaseDurationDefinition:
        """A new definition from a spec."""
        stored = anchors_to_store(*_spec_anchors(spec, refs), move=move)
        return CaseDurationDefinition(
            workspace_id=workspace_id,
            name=spec.name,
            description=spec.description,
            **stored.columns(),
        )

    @staticmethod
    def _update_duration(
        duration: CaseDurationDefinition,
        spec: CaseDurationResourceSpec,
        refs: _WorkspaceRefs,
        *,
        move: MoveState,
    ) -> bool:
        """Reconcile an existing definition with a spec.

        A side the spec names as it is exported stays as it is stored,
        converted or not.

        Returns:
            Whether the anchors as shown changed, so stored durations need a
            backfill. Converting a side, or keeping its conversion, computes
            the same durations.
        """
        existing = read_stored_anchors(duration)
        start, end = _spec_anchors(spec, refs)
        duration.name = spec.name
        duration.description = spec.description
        return apply_anchor_write(duration, existing, start, end, move=move)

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
