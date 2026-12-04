"""Workspace sync of event sources and object storage triggers."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config as app_config
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.models import (
    AgentPreset,
    EventSource,
    Table,
    TableColumn,
    Trigger,
    Workspace,
)
from tracecat.exceptions import ScopeDeniedError
from tracecat.git.types import GitUrl
from tracecat.managed_resources.rollout import (
    _without_triggers,  # pyright: ignore[reportPrivateUsage]
)
from tracecat.registry.lock.types import RegistryLock
from tracecat.service import BaseOrgService
from tracecat.sync import PullDiagnostic, PullOptions, PullResult
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    EventSourceKind,
    ProvisioningStatus,
    SubscriptionStatus,
    TableTriggerOperation,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    AwsSnsManagedSourceConfig,
    AwsSnsSourceConfig,
    EventSourceCreate,
    ObjectStorageTriggerConfig,
    ObjectStorageTriggerConfigRead,
    TableTriggerConfig,
    TriggerBindingCreate,
    TriggerCreate,
)
from tracecat.triggers.service import TriggersService
from tracecat.workspace_sync.adapters import (
    AGENT_PRESET_RESOURCE_ADAPTER,
    EVENT_SOURCE_RESOURCE_ADAPTER,
    TABLE_RESOURCE_ADAPTER,
    TRIGGER_RESOURCE_ADAPTER,
)
from tracecat.workspace_sync.adapters.base import SyncMappingService
from tracecat.workspace_sync.adapters.registry import workspace_spec_from_maps
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.exceptions import PushPathConflictError
from tracecat.workspace_sync.operations.domain import durable_pull_preview
from tracecat.workspace_sync.schemas import (
    EVENT_SOURCE_ROOT,
    MANIFEST_FILENAME,
    AwsSnsSourceSettingsSpec,
    EventSourceResourceSpec,
    ObjectStorageTriggerSettingsSpec,
    ResourceRef,
    TableTriggerSettingsSpec,
    TriggerResourceSpec,
    WorkspaceManifest,
    WorkspaceProjection,
    WorkspaceRemoteSnapshot,
    WorkspaceSpec,
)
from tracecat.workspace_sync.serialization import canonical_json_text
from tracecat.workspace_sync.service import (
    WorkspaceSyncService,
    _export_read_scopes_for_projection,
    _export_read_scopes_for_spec,
    _pull_scopes_for_spec,
)
from tracecat.workspace_sync.transport import VcsTreeSnapshot
from tracecat.workspace_sync.types import PushProjection

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

TOPIC = "arn:aws:sns:us-east-1:123456789012:bucket-events"
OTHER_TOPIC = "arn:aws:sns:us-east-1:123456789012:other-events"
MANAGED_TOPIC = "arn:aws:sns:us-east-1:987654321098:tracecat-ingest-0123456789abcdef"
INSTRUCTION = "Summarize the new object."


class _SyncService(SyncMappingService):
    service_name = "workspace_sync_test"


@pytest.fixture
def entitlements() -> set[Entitlement]:
    return set(Entitlement)


@pytest.fixture(autouse=True)
def entitled(monkeypatch: pytest.MonkeyPatch, entitlements: set[Entitlement]) -> None:
    async def _entitled(self: BaseOrgService, entitlement: Entitlement) -> bool:
        return entitlement in entitlements

    monkeypatch.setattr(BaseOrgService, "has_entitlement", _entitled)
    monkeypatch.setattr(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    )


@pytest.fixture(autouse=True)
def managed_sns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_config, "TRACECAT__MANAGED_SNS_ENABLED", True)
    monkeypatch.setattr(
        app_config, "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", ["us-east-1"]
    )


@pytest.fixture
async def dest_role(
    session: AsyncSession, svc_workspace: Workspace
) -> AsyncIterator[Role]:
    """A second workspace in the same organization, to pull into."""
    workspace = Workspace(name="dest", organization_id=svc_workspace.organization_id)
    session.add(workspace)
    await session.commit()
    yield Role(
        type="user",
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


async def _preset(session: AsyncSession, role: Role, slug: str) -> AgentPreset:
    assert role.workspace_id is not None
    preset = AgentPreset(
        workspace_id=role.workspace_id,
        name=slug.title(),
        slug=slug,
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.commit()
    return preset


async def _table(session: AsyncSession, role: Role, name: str = "alerts") -> Table:
    assert role.workspace_id is not None
    table = Table(workspace_id=role.workspace_id, name=name)
    session.add(table)
    await session.flush()
    session.add(TableColumn(table_id=table.id, name="severity", type="TEXT"))
    await session.commit()
    return table


async def _table_specs(session: AsyncSession, role: Role) -> dict[str, BaseModel]:
    sync = _SyncService(session=session, role=role)
    return (await TABLE_RESOURCE_ADAPTER.project(sync)).specs


async def _byo_source(
    session: AsyncSession, role: Role, *, topic: str = TOPIC, name: str = "Uploads"
) -> EventSource:
    return await TriggersService(session, role).create_event_source(
        EventSourceCreate(
            name=name,
            status=TriggerStatus.ONLINE,
            config=AwsSnsSourceConfig(
                kind=EventSourceKind.AWS_SNS, topic_arn=topic, bucket="uploads"
            ),
        )
    )


async def _managed_source(session: AsyncSession, role: Role) -> EventSource:
    """A managed source as the provisioner leaves it: topic made, ready."""
    source = await TriggersService(session, role).create_event_source(
        EventSourceCreate(
            name="Managed uploads",
            status=TriggerStatus.ONLINE,
            config=AwsSnsManagedSourceConfig(
                kind=EventSourceKind.AWS_SNS_MANAGED,
                bucket="uploads",
                aws_account_id="123456789012",
                region="us-east-1",
            ),
        )
    )
    source.config = {**source.config, "topic_arn": MANAGED_TOPIC}
    source.provisioning_status = ProvisioningStatus.READY.value
    source.subscription_status = SubscriptionStatus.CONFIRMED.value
    source.subscription_ref = f"{MANAGED_TOPIC}:subscription"
    await session.commit()
    return source


async def _object_trigger(
    session: AsyncSession,
    role: Role,
    source: EventSource,
    preset: AgentPreset | None = None,
) -> Trigger:
    service = TriggersService(session, role)
    trigger = await service.create_trigger(
        TriggerCreate(
            name="New uploads",
            status=TriggerStatus.ONLINE,
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE,
                source_id=source.id,
                key_prefix="incoming/",
            ),
        )
    )
    if preset is not None:
        await service.create_binding(
            trigger.id,
            TriggerBindingCreate(
                target=AgentBindingTarget(
                    type=TriggerTargetType.AGENT,
                    agent_preset_id=preset.id,
                    instruction=INSTRUCTION,
                )
            ),
        )
    return trigger


async def _push(session: AsyncSession, role: Role) -> dict[str, str]:
    """Repository files as a push of ``role``'s workspace writes them."""
    projection = await WorkspaceSyncService(session, role).project_workspace(
        create_missing_mappings=True, validate_export=True
    )
    await session.commit()
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        **projection.files,
    }


def _files_of(spec: WorkspaceSpec) -> dict[str, str]:
    """Repository files holding ``spec``'s sources, triggers, tables and presets."""
    files = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for adapter in (
        EVENT_SOURCE_RESOURCE_ADAPTER,
        TRIGGER_RESOURCE_ADAPTER,
        TABLE_RESOURCE_ADAPTER,
        AGENT_PRESET_RESOURCE_ADAPTER,
    ):
        for source_id, resource in adapter.specs(spec).items():
            path = adapter.path_for_key(adapter.path_key(source_id, resource))
            files[path] = adapter.serialize_primary(resource)
    return files


async def _pull(session: AsyncSession, role: Role, files: dict[str, str]) -> PullResult:
    sync = WorkspaceSyncService(session, role)
    snapshot, diagnostics = await sync.parse_files(files, commit_sha="d" * 40)
    assert diagnostics == []
    return await sync._import_snapshot(snapshot, sync_schedules=False)


async def _preview(
    session: AsyncSession, role: Role, files: dict[str, str]
) -> PullResult:
    sync = WorkspaceSyncService(session, role)
    snapshot, diagnostics = await sync.parse_files(files, commit_sha="e" * 40)
    assert diagnostics == []
    prepared = await sync.prepare_pull_preview(snapshot, sync_schedules=False)
    assert isinstance(prepared.preview, PullResult)
    return prepared.preview


async def _sources(session: AsyncSession, role: Role) -> list[EventSource]:
    return list(
        await session.scalars(
            select(EventSource).where(EventSource.workspace_id == role.workspace_id)
        )
    )


async def _triggers(session: AsyncSession, role: Role) -> list[Trigger]:
    return list(
        await session.scalars(
            select(Trigger).where(Trigger.workspace_id == role.workspace_id)
        )
    )


async def _push_onto(
    session: AsyncSession,
    role: Role,
    base: VcsTreeSnapshot,
    *,
    resources: list[ResourceRef] | None = None,
) -> PushProjection:
    """What a push of ``role``'s workspace onto ``base`` writes and deletes.

    A full push, unless ``resources`` selects what it exports.
    """

    async def no_include() -> str | None:
        return None

    return await WorkspaceSyncService(session, role).project_push(
        resources=resources,
        include_schedules=False,
        package_include=None,
        remote_include=no_include,
        create_missing_mappings=False,
        base=base,
    )


def _codes(diagnostics: list[PullDiagnostic]) -> list[str]:
    return [d.details["code"] for d in diagnostics]


def _source_spec(
    *, source_id: str | None = None, topic: str = TOPIC, name: str = "Uploads"
) -> EventSourceResourceSpec:
    return EventSourceResourceSpec(
        id=source_id or str(uuid.uuid4()),
        name=name,
        kind=EventSourceKind.AWS_SNS,
        status=TriggerStatus.ONLINE,
        settings=AwsSnsSourceSettingsSpec(topic_arn=topic),
    )


def _trigger_on(source: EventSourceResourceSpec) -> TriggerResourceSpec:
    return TriggerResourceSpec(
        id=str(uuid.uuid4()),
        name=f"New {source.name} objects",
        kind=TriggerKind.OBJECT_STORAGE,
        status=TriggerStatus.ONLINE,
        settings=ObjectStorageTriggerSettingsSpec(source=source.id),
    )


# ----- File format -----


def test_spec_validates_settings_as_the_service_does() -> None:
    managed = EventSourceResourceSpec.model_validate(
        {
            "id": str(uuid.uuid4()).upper(),
            "name": " Managed ",
            "kind": "aws_sns_managed",
            "settings": {
                "bucket": "arn:aws:s3:::uploads",
                "aws_account_id": "123456789012",
                "region": "US-EAST-1",
            },
        }
    )
    assert managed.name == "Managed"
    assert managed.settings.model_dump() == {
        "bucket": "uploads",
        "aws_account_id": "123456789012",
        "region": "us-east-1",
    }
    for bad in (
        {"kind": "aws_sns", "settings": {"topic_arn": "not-an-arn"}},
        {"kind": "aws_sns", "settings": {"bucket": "b", "aws_account_id": "1"}},
        {"kind": "aws_sns_managed", "settings": {"topic_arn": TOPIC}},
        # Endpoint URLs and topic ARNs of managed sources are never accepted.
        {"kind": "aws_sns", "settings": {"topic_arn": TOPIC, "endpoint_url": "x"}},
        {
            "kind": "aws_sns_managed",
            "settings": {
                "bucket": "uploads",
                "aws_account_id": "123456789012",
                "region": "us-east-1",
                "topic_arn": MANAGED_TOPIC,
            },
        },
    ):
        with pytest.raises(ValidationError):
            EventSourceResourceSpec.model_validate(
                {"id": str(uuid.uuid4()), "name": "S", **bad}
            )
    with pytest.raises(ValidationError, match="do not fit"):
        TriggerResourceSpec.model_validate(
            {
                "id": str(uuid.uuid4()),
                "name": "T",
                "kind": "table",
                "settings": {"source": str(uuid.uuid4())},
            }
        )


def test_manifest_written_before_event_sources_still_parses() -> None:
    manifest = WorkspaceManifest().model_dump(mode="json")
    del manifest["resources"]["event_sources"]
    parsed = WorkspaceManifest.model_validate(manifest)
    assert parsed.resources.event_sources == f"{EVENT_SOURCE_ROOT}/"
    assert WorkspaceSpec().event_sources == {}


# ----- Round trip -----


async def test_byo_source_and_trigger_round_trip_without_endpoint_secrets(
    session: AsyncSession, svc_role: Role, dest_role: Role
) -> None:
    """The source and its trigger land in another workspace with their own
    endpoint; the preview says to subscribe it to the topic."""
    source = await _byo_source(session, svc_role)
    preset = await _preset(session, svc_role, "triage")
    await _object_trigger(session, svc_role, source, preset)

    files = await _push(session, svc_role)

    source_files = [p for p in files if p.startswith(f"{EVENT_SOURCE_ROOT}/")]
    assert source_files == [f"{EVENT_SOURCE_ROOT}/Uploads.yml"]
    text = "\n".join(files.values())
    assert source.endpoint_token not in text
    assert "endpoint" not in text.lower()
    assert "subscription" not in text.lower()
    assert TOPIC in files[source_files[0]]

    preview = await _preview(session, dest_role, files)
    assert preview.success, preview.diagnostics
    assert _codes(preview.warnings) == ["event_source_setup_required"]
    assert TOPIC in preview.warnings[0].message

    result = await _pull(session, dest_role, files)
    assert result.success, result.diagnostics
    assert _codes(result.warnings) == ["event_source_setup_required"]

    (pulled,) = await _sources(session, dest_role)
    assert pulled.id != source.id
    assert pulled.endpoint_token != source.endpoint_token
    assert (pulled.kind, pulled.name, pulled.status) == ("aws_sns", "Uploads", "online")
    assert pulled.config == {"topic_arn": TOPIC, "bucket": "uploads"}
    assert pulled.subscription_status == SubscriptionStatus.PENDING.value
    (trigger,) = await _triggers(session, dest_role)
    read = await TriggersService(session, dest_role).get_trigger(trigger.id)
    assert isinstance(read.config, ObjectStorageTriggerConfigRead)
    assert (read.config.source_id, read.config.key_prefix) == (pulled.id, "incoming/")
    assert read.status == TriggerStatus.ONLINE
    dest_preset = await session.scalar(
        select(AgentPreset.id).where(AgentPreset.workspace_id == dest_role.workspace_id)
    )
    assert [(b.target_id, b.instruction) for b in read.bindings] == [
        (dest_preset, INSTRUCTION)
    ]

    # Re-exporting the destination writes the same files; a second pull of
    # them changes nothing and needs no step in AWS.
    reexport = await WorkspaceSyncService(session, dest_role).project_workspace(
        create_missing_mappings=False
    )
    assert [
        (spec.name, spec.settings) for spec in reexport.spec.event_sources.values()
    ] == [("Uploads", AwsSnsSourceSettingsSpec(topic_arn=TOPIC, bucket="uploads"))]
    assert [spec.settings for spec in reexport.spec.triggers.values()] == [
        ObjectStorageTriggerSettingsSpec(
            source=next(iter(reexport.spec.event_sources)), key_prefix="incoming/"
        )
    ]
    again = await _preview(session, dest_role, files)
    assert again.warnings == []
    assert [s.id for s in await _sources(session, dest_role)] == [pulled.id]


async def test_managed_source_round_trips_and_provisions_its_own_topic(
    session: AsyncSession, svc_role: Role, dest_role: Role
) -> None:
    source = await _managed_source(session, svc_role)
    await _object_trigger(session, svc_role, source)

    files = await _push(session, svc_role)

    text = "\n".join(files.values())
    assert MANAGED_TOPIC not in text
    assert source.endpoint_token not in text
    assert "123456789012" in text and "uploads" in text

    result = await _pull(session, dest_role, files)
    assert result.success, result.diagnostics
    assert _codes(result.warnings) == ["event_source_setup_required"]
    assert "'uploads'" in result.warnings[0].message
    assert "topic ARN" in result.warnings[0].message
    (pulled,) = await _sources(session, dest_role)
    assert pulled.kind == EventSourceKind.AWS_SNS_MANAGED.value
    assert pulled.provisioning_status == ProvisioningStatus.PENDING.value
    assert pulled.config == {
        "bucket": "uploads",
        "aws_account_id": "123456789012",
        "region": "us-east-1",
    }
    (trigger,) = await _triggers(session, dest_role)
    read = await TriggersService(session, dest_role).get_trigger(trigger.id)
    assert isinstance(read.config, ObjectStorageTriggerConfigRead)
    assert read.config.source_id == pulled.id


async def test_pull_updates_a_source_in_place_and_lists_a_moved_topic(
    session: AsyncSession, svc_role: Role
) -> None:
    spec = _source_spec()
    first = await _pull(
        session, svc_role, _files_of(WorkspaceSpec(event_sources={spec.id: spec}))
    )
    assert first.success, first.diagnostics
    (created,) = await _sources(session, svc_role)

    moved = spec.model_copy(
        update={
            "name": "Renamed",
            "settings": AwsSnsSourceSettingsSpec(topic_arn=OTHER_TOPIC),
        }
    )
    files = _files_of(WorkspaceSpec(event_sources={moved.id: moved}))
    preview = await _preview(session, svc_role, files)
    assert _codes(preview.warnings) == ["event_source_setup_required"]
    assert OTHER_TOPIC in preview.warnings[0].message

    result = await _pull(session, svc_role, files)
    assert result.success, result.diagnostics
    (updated,) = await _sources(session, svc_role)
    assert updated.id == created.id
    assert (updated.name, updated.config["topic_arn"]) == ("Renamed", OTHER_TOPIC)


# ----- What the destination can't create -----


async def test_pull_without_the_entitlement_skips_sources_and_lists_them(
    session: AsyncSession, svc_role: Role, entitlements: set[Entitlement]
) -> None:
    """Q2: skip object storage triggers and their sources, keep the rest."""
    entitlements.discard(Entitlement.OBJECT_TRIGGERS)
    source = _source_spec()
    trigger = _trigger_on(source)
    table = await _table(session, svc_role)
    table_trigger = TriggerResourceSpec(
        id=str(uuid.uuid4()),
        name="New rows",
        kind=TriggerKind.TABLE,
        settings=TableTriggerSettingsSpec(
            table=table.name, operations=[TableTriggerOperation.INSERT]
        ),
    )
    files = _files_of(
        workspace_spec_from_maps(
            {
                "event_sources": {source.id: source},
                "triggers": {trigger.id: trigger, table_trigger.id: table_trigger},
                "tables": await _table_specs(session, svc_role),
            }
        )
    )

    preview = await _preview(session, svc_role, files)
    assert preview.success, preview.diagnostics
    assert sorted(_codes(preview.warnings)) == [
        "event_source_not_pulled",
        "trigger_not_pulled",
    ]
    assert all("plan" in w.message for w in preview.warnings)
    assert SyncResourceType.EVENT_SOURCE.value not in {
        d.resource_type for d in preview.resource_diffs or []
    }

    result = await _pull(session, svc_role, files)
    assert result.success, result.diagnostics
    assert len(result.warnings) == 2
    assert await _sources(session, svc_role) == []
    assert [t.kind for t in await _triggers(session, svc_role)] == ["table"]

    # A later pull, once entitled, brings them in.
    entitlements.add(Entitlement.OBJECT_TRIGGERS)
    later = await _pull(session, svc_role, files)
    assert later.success, later.diagnostics
    assert len(await _sources(session, svc_role)) == 1
    assert sorted(t.kind for t in await _triggers(session, svc_role)) == [
        "object_storage",
        "table",
    ]


async def test_push_without_the_entitlement_leaves_them_out(
    session: AsyncSession, svc_role: Role, entitlements: set[Entitlement]
) -> None:
    source = await _byo_source(session, svc_role)
    await _object_trigger(session, svc_role, source)
    entitlements.discard(Entitlement.OBJECT_TRIGGERS)

    sync = WorkspaceSyncService(session, svc_role)
    projection = await sync.project_workspace(create_missing_mappings=False)

    assert projection.spec.event_sources == {}
    assert projection.spec.triggers == {}
    roots = await sync.entitled_resource_roots(projection.manifest.resources)
    assert EVENT_SOURCE_ROOT not in roots


@pytest.mark.parametrize("whole_type", [False, True])
@pytest.mark.parametrize(
    ("lacking", "owned"),
    [
        (None, ["triggers"]),
        (Entitlement.OBJECT_TRIGGERS, ["triggers/table.yml"]),
        (Entitlement.TABLE_TRIGGERS, ["triggers/object.yml"]),
    ],
)
async def test_push_of_every_trigger_deletes_only_files_of_entitled_kinds(
    session: AsyncSession,
    svc_role: Role,
    entitlements: set[Entitlement],
    lacking: Entitlement | None,
    owned: list[str],
    whole_type: bool,
) -> None:
    # Another workspace pushed one trigger of each kind; this one has none.
    # A plan with one kind can't project the other, so its full push must
    # leave the other kind's file in place.
    if lacking is not None:
        entitlements.discard(lacking)
    base = VcsTreeSnapshot(
        commit_sha="b" * 40,
        tree_sha=None,
        files={
            "triggers/table.yml": "version: 1\ntype: trigger\nkind: table\n",
            "triggers/object.yml": "version: 1\ntype: trigger\nkind: object_storage\n",
            "triggers/notes.yml": "not: [a trigger",
        },
    )

    # A full push, or a push of the whole trigger type.
    resources = (
        [ResourceRef(resource_type=SyncResourceType.TRIGGER)] if whole_type else None
    )
    push = await _push_onto(session, svc_role, base, resources=resources)

    assert [root for root in push.delete_roots if root.startswith("triggers")] == owned


async def test_full_push_refuses_to_write_over_a_trigger_of_a_kind_it_cant_sync(
    session: AsyncSession, svc_role: Role, entitlements: set[Entitlement]
) -> None:
    """After losing ``object_triggers``, a table trigger named like an object
    storage trigger on the branch would replace its file: refuse instead."""
    table = await _table(session, svc_role)
    trigger = TriggerResourceSpec(
        id=str(uuid.uuid4()),
        name="Uploads",
        kind=TriggerKind.TABLE,
        status=TriggerStatus.OFFLINE,
        settings=TableTriggerSettingsSpec(
            table=table.name, operations=[TableTriggerOperation.INSERT]
        ),
    )
    files = _files_of(
        workspace_spec_from_maps(
            {
                "tables": await _table_specs(session, svc_role),
                "triggers": {trigger.id: trigger},
            }
        )
    )
    assert (await _pull(session, svc_role, files)).success
    entitlements.discard(Entitlement.OBJECT_TRIGGERS)
    base = VcsTreeSnapshot(
        commit_sha="b" * 40,
        tree_sha=None,
        files={"triggers/Uploads.yml": "type: trigger\nkind: object_storage\n"},
    )

    with pytest.raises(PushPathConflictError, match="triggers/Uploads.yml"):
        await _push_onto(session, svc_role, base)


async def test_pushing_an_object_trigger_needs_no_table_scope(
    session: AsyncSession, svc_role: Role, entitlements: set[Entitlement]
) -> None:
    """Only the selected triggers' kinds decide the push's read scopes."""
    table = await _table(session, svc_role)
    await TriggersService(session, svc_role).create_trigger(
        TriggerCreate(
            name="New rows",
            status=TriggerStatus.OFFLINE,
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
            ),
        )
    )
    object_trigger = await _object_trigger(
        session, svc_role, await _byo_source(session, svc_role)
    )
    # Every table scope: ``table:update`` and the others imply ``table:read``.
    role = svc_role.model_copy(
        update={
            "scopes": frozenset(
                scope for scope in ADMIN_SCOPES if not scope.startswith("table:")
            )
        }
    )
    sync = _SyncService(session=session, role=role)

    await TRIGGER_RESOURCE_ADAPTER.validate_export(sync, {object_trigger.id})
    with pytest.raises(ScopeDeniedError):
        await TRIGGER_RESOURCE_ADAPTER.validate_export(sync, None)
    # A plan without ``table_triggers`` exports no table trigger.
    entitlements.discard(Entitlement.TABLE_TRIGGERS)
    await TRIGGER_RESOURCE_ADAPTER.validate_export(sync, None)


def test_deleting_object_trigger_files_needs_no_table_scope() -> None:
    """A push that moves an object storage trigger deletes its old file."""
    source = _source_spec()
    trigger = _trigger_on(source)
    projection = WorkspaceProjection(
        manifest=WorkspaceManifest(),
        spec=WorkspaceSpec(
            event_sources={source.id: source}, triggers={trigger.id: trigger}
        ),
        files={},
    )

    scopes = _export_read_scopes_for_projection(projection, ["triggers/Old-name.yml"])

    assert "trigger:read" in scopes
    assert "table:read" not in scopes
    assert "table:read" in _export_read_scopes_for_projection(projection, ["triggers"])


async def test_managed_source_this_deployment_cant_provision_is_skipped(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_config, "TRACECAT__MANAGED_SNS_ENABLED", False)
    managed = EventSourceResourceSpec.model_validate(
        {
            "id": str(uuid.uuid4()),
            "name": "Managed",
            "kind": "aws_sns_managed",
            "settings": {
                "bucket": "uploads",
                "aws_account_id": "123456789012",
                "region": "us-east-1",
            },
        }
    )
    byo = _source_spec()
    on_managed, on_byo = _trigger_on(managed), _trigger_on(byo)
    files = _files_of(
        WorkspaceSpec(
            event_sources={managed.id: managed, byo.id: byo},
            triggers={on_managed.id: on_managed, on_byo.id: on_byo},
        )
    )

    result = await _pull(session, svc_role, files)

    assert result.success, result.diagnostics
    assert sorted(_codes(result.warnings)) == [
        "event_source_not_pulled",
        "event_source_setup_required",
        "trigger_not_pulled",
    ]
    assert [s.kind for s in await _sources(session, svc_role)] == ["aws_sns"]
    (trigger,) = await _triggers(session, svc_role)
    assert trigger.id != uuid.UUID(on_managed.id)


# ----- References -----


async def test_trigger_whose_source_is_not_in_the_commit_blocks_the_pull(
    session: AsyncSession, svc_role: Role
) -> None:
    """As a missing table does: the trigger can't exist without its source,
    even when this workspace has a source with that id."""
    local = await _byo_source(session, svc_role)
    orphan = _trigger_on(_source_spec(source_id=str(local.id)))
    spec = WorkspaceSpec(triggers={orphan.id: orphan})

    check = TRIGGER_RESOURCE_ADAPTER.reference_check(
        spec, paths={SyncResourceType.TRIGGER: {orphan.id: "triggers/a.yml"}}
    )
    assert _codes(check.errors) == ["trigger_source_not_found"]
    result = await _pull(session, svc_role, _files_of(spec))
    assert not result.success
    assert await _triggers(session, svc_role) == []


async def test_pull_never_reads_another_workspaces_source(
    session: AsyncSession, svc_role: Role, dest_role: Role
) -> None:
    """A file id equal to a source in another workspace makes a new source here."""
    other = await _byo_source(session, svc_role)
    spec = _source_spec(source_id=str(other.id), name="Copied")
    trigger = _trigger_on(spec)
    files = _files_of(
        WorkspaceSpec(event_sources={spec.id: spec}, triggers={trigger.id: trigger})
    )

    result = await _pull(session, dest_role, files)

    assert result.success, result.diagnostics
    (pulled,) = await _sources(session, dest_role)
    assert pulled.id != other.id
    (dest_trigger,) = await _triggers(session, dest_role)
    read = await TriggersService(session, dest_role).get_trigger(dest_trigger.id)
    assert isinstance(read.config, ObjectStorageTriggerConfigRead)
    assert read.config.source_id == pulled.id
    await session.refresh(other)
    assert other.name == "Uploads"


async def test_unmapped_source_of_the_same_topic_is_adopted(
    session: AsyncSession, svc_role: Role
) -> None:
    """A workspace has one source per topic: the pull takes over the one it
    has, which is already subscribed, so no AWS step is listed."""
    local = await _byo_source(session, svc_role, name="Hand made")
    spec = _source_spec(name="From Git")
    files = _files_of(WorkspaceSpec(event_sources={spec.id: spec}))

    preview = await _preview(session, svc_role, files)
    assert preview.success, preview.diagnostics
    assert preview.warnings == []

    result = await _pull(session, svc_role, files)
    assert result.success, result.diagnostics
    (source,) = await _sources(session, svc_role)
    assert (source.id, source.name) == (local.id, "From Git")


async def test_topic_already_synced_under_another_id_blocks_the_pull(
    session: AsyncSession, svc_role: Role
) -> None:
    first = _source_spec(name="First")
    assert (
        await _pull(
            session, svc_role, _files_of(WorkspaceSpec(event_sources={first.id: first}))
        )
    ).success
    second = _source_spec(name="Second")
    duplicate = _source_spec(name="Duplicate")
    files = _files_of(
        WorkspaceSpec(event_sources={second.id: second, duplicate.id: duplicate})
    )

    preview = await _preview(session, svc_role, files)

    assert not preview.success
    assert _codes(preview.diagnostics) == [
        "event_source_topic_in_use",
        "event_source_topic_in_use",
    ]


async def test_a_local_source_is_taken_by_one_file_only(
    session: AsyncSession, svc_role: Role
) -> None:
    """A file naming a source by its own id takes it before another file can
    adopt it by topic, so two files never land on one source."""
    local = await _byo_source(session, svc_role, name="Hand made")
    moved = _source_spec(source_id=str(local.id), topic=OTHER_TOPIC, name="Moved")
    newcomer = _source_spec(name="Newcomer")
    files = _files_of(
        WorkspaceSpec(event_sources={moved.id: moved, newcomer.id: newcomer})
    )

    preview = await _preview(session, svc_role, files)

    # The newcomer's topic is still the local source's until the pull moves
    # it, so the pull can't create it; it would fail at apply.
    assert not preview.success
    assert _codes(preview.diagnostics) == ["event_source_topic_in_use"]
    assert preview.diagnostics[0].details["event_source"] == newcomer.id


async def test_moving_a_synced_source_onto_a_held_topic_blocks_the_pull(
    session: AsyncSession, svc_role: Role
) -> None:
    synced = _source_spec(name="Synced")
    files = _files_of(WorkspaceSpec(event_sources={synced.id: synced}))
    assert (await _pull(session, svc_role, files)).success
    await _byo_source(session, svc_role, topic=OTHER_TOPIC, name="Other")
    moved = synced.model_copy(
        update={"settings": AwsSnsSourceSettingsSpec(topic_arn=OTHER_TOPIC)}
    )

    preview = await _preview(
        session, svc_role, _files_of(WorkspaceSpec(event_sources={moved.id: moved}))
    )

    assert not preview.success
    assert _codes(preview.diagnostics) == ["event_source_topic_in_use"]


def test_object_storage_triggers_need_no_table_scope() -> None:
    source = _source_spec()
    trigger = _trigger_on(source)
    spec = WorkspaceSpec(
        event_sources={source.id: source}, triggers={trigger.id: trigger}
    )

    assert "table:read" not in _pull_scopes_for_spec(spec, dry_run=True)
    assert "table:read" not in _pull_scopes_for_spec(spec, dry_run=False)
    assert "table:read" not in _export_read_scopes_for_spec(spec)


async def test_pull_without_the_entitlement_needs_no_trigger_scope(
    session: AsyncSession,
    svc_role: Role,
    entitlements: set[Entitlement],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Q2 through the pull API: what the pull skips needs no scope."""
    entitlements.discard(Entitlement.OBJECT_TRIGGERS)
    source = _source_spec()
    trigger = _trigger_on(source)
    files = _files_of(
        WorkspaceSpec(event_sources={source.id: source}, triggers={trigger.id: trigger})
    )
    role = svc_role.model_copy(
        update={
            "scopes": frozenset(
                scope for scope in ADMIN_SCOPES if not scope.startswith("trigger:")
            )
        }
    )
    sync = WorkspaceSyncService(session, role)
    transport = AsyncMock()
    transport.read_files.return_value = VcsTreeSnapshot(
        commit_sha="d" * 40, tree_sha=None, files=files
    )
    monkeypatch.setattr(sync, "_transport_for_provider", lambda: transport)
    monkeypatch.setattr(
        sync,
        "_workspace_git_url",
        AsyncMock(return_value=GitUrl(host="github.com", org="example", repo="sync")),
    )

    for dry_run in (True, False):
        result = await sync.pull(
            options=PullOptions(commit_sha="d" * 40, dry_run=dry_run)
        )
        assert result.success, result.diagnostics
        assert sorted(_codes(result.warnings)) == [
            "event_source_not_pulled",
            "trigger_not_pulled",
        ]
    assert await _sources(session, svc_role) == []


async def test_a_source_recreated_after_its_sync_is_adopted(
    session: AsyncSession, svc_role: Role
) -> None:
    """A mapping to a deleted source doesn't stop the file from taking the
    source the user made again for its topic."""
    spec = _source_spec(name="Synced")
    files = _files_of(WorkspaceSpec(event_sources={spec.id: spec}))
    assert (await _pull(session, svc_role, files)).success
    (synced,) = await _sources(session, svc_role)
    await TriggersService(session, svc_role).delete_event_source(synced.id)
    remade = await _byo_source(session, svc_role, name="Remade")

    result = await _pull(session, svc_role, files)

    assert result.success, result.diagnostics
    (source,) = await _sources(session, svc_role)
    assert (source.id, source.name) == (remade.id, "Synced")


async def test_preview_refuses_a_managed_source_past_the_cap(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        app_config, "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", 1
    )
    await _managed_source(session, svc_role)
    managed = EventSourceResourceSpec.model_validate(
        {
            "id": str(uuid.uuid4()),
            "name": "Another managed",
            "kind": "aws_sns_managed",
            "settings": {
                "bucket": "other-uploads",
                "aws_account_id": "123456789012",
                "region": "us-east-1",
            },
        }
    )

    preview = await _preview(
        session, svc_role, _files_of(WorkspaceSpec(event_sources={managed.id: managed}))
    )

    assert not preview.success
    assert _codes(preview.diagnostics) == ["event_source_limit_reached"]


# ----- Earlier commits, rollouts, durable previews -----


async def test_step_one_commit_imports_as_before(
    session: AsyncSession, svc_role: Role
) -> None:
    """A commit with a table trigger and an old manifest imports unchanged."""
    table = await _table(session, svc_role)
    trigger = TriggerResourceSpec(
        id=str(uuid.uuid4()),
        name="New rows",
        kind=TriggerKind.TABLE,
        status=TriggerStatus.ONLINE,
        settings=TableTriggerSettingsSpec(
            table=table.name, operations=[TableTriggerOperation.INSERT]
        ),
    )
    files = _files_of(
        workspace_spec_from_maps(
            {
                "triggers": {trigger.id: trigger},
                "tables": await _table_specs(session, svc_role),
            }
        )
    )
    manifest = WorkspaceManifest().model_dump(mode="json")
    del manifest["resources"]["event_sources"]
    files[MANIFEST_FILENAME] = canonical_json_text(manifest)

    result = await _pull(session, svc_role, files)

    assert result.success, result.diagnostics
    assert result.warnings == []
    assert [t.kind for t in await _triggers(session, svc_role)] == ["table"]
    assert await _sources(session, svc_role) == []


def test_managed_rollouts_carry_no_event_sources() -> None:
    source = _source_spec()
    path = f"{EVENT_SOURCE_ROOT}/uploads.yml"
    snapshot = WorkspaceRemoteSnapshot(
        commit_sha="a" * 40,
        files={path: "x", MANIFEST_FILENAME: "{}"},
        spec=WorkspaceSpec(event_sources={source.id: source}),
        paths={SyncResourceType.EVENT_SOURCE: {source.id: path}},
    )

    stripped = _without_triggers(snapshot)

    assert stripped.spec.event_sources == {}
    assert stripped.files == {MANIFEST_FILENAME: "{}"}
    assert SyncResourceType.EVENT_SOURCE not in stripped.paths


async def test_durable_preview_lists_setup_steps_only_for_sources_it_writes(
    session: AsyncSession, svc_role: Role, entitlements: set[Entitlement]
) -> None:
    spec = _source_spec()
    files = _files_of(WorkspaceSpec(event_sources={spec.id: spec}))
    new = await _preview(session, svc_role, files)
    assert _codes(durable_pull_preview(new).warnings) == ["event_source_setup_required"]

    entitlements.discard(Entitlement.OBJECT_TRIGGERS)
    skipped = await _preview(session, svc_role, files)
    assert _codes(durable_pull_preview(skipped).warnings) == ["event_source_not_pulled"]


async def test_service_can_leave_the_source_commit_to_the_caller(
    session: AsyncSession, svc_role: Role
) -> None:
    service = TriggersService(session, svc_role)
    async with session.begin_nested() as savepoint:
        source = await service.create_event_source(
            EventSourceCreate(
                name="Draft",
                config=AwsSnsSourceConfig(
                    kind=EventSourceKind.AWS_SNS, topic_arn=TOPIC
                ),
            ),
            commit=False,
        )
        source_id = source.id
        assert session.in_nested_transaction()
        await savepoint.rollback()

    assert (
        await session.scalar(select(EventSource).where(EventSource.id == source_id))
        is None
    )
