"""Event source resource adapter: one file per source of object storage events.

Reads and writes go through :class:`~tracecat.triggers.service.TriggersService`,
the service behind the Triggers tab and the MCP tools, so a pull runs the same
checks: managed SNS enabled and the region allowed, the per-workspace cap, one
source per SNS topic, and the right to run what an online source feeds.

A file holds what the user chose: the kind, name, status, and the topic or
bucket. What each workspace makes for itself stays out of Git: the endpoint
URL and its token, the subscription, and a managed source's topic. So a pull
that creates a source leaves the user one step in AWS, which the pull preview
lists: subscribe the new endpoint URL to their topic (bring your own SNS), or
point the bucket's notifications at the new managed topic.

Object storage triggers and their sources need the ``object_triggers``
entitlement. A pull into an organization without it, or a managed source on a
deployment that cannot provision it, skips them with a warning
(:func:`without_unavailable_sources`) instead of failing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal, TypedDict

from pydantic import BaseModel
from sqlalchemy import ColumnElement, func, select

from tracecat import config as app_config
from tracecat.db.models import EventSource
from tracecat.db.soft_delete import with_deleted
from tracecat.pagination import PageParams
from tracecat.sync import PullDiagnostic
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import EventSourceKind, ProvisioningStatus
from tracecat.triggers.schemas import (
    AwsSnsManagedSourceConfig,
    AwsSnsManagedSourceConfigRead,
    AwsSnsSourceConfig,
    EventSourceConfig,
    EventSourceConfigRead,
    EventSourceCreate,
    EventSourceRead,
    EventSourceUpdate,
    ManagedSnsSettingsRead,
)
from tracecat.triggers.service import TriggersService, read_event_source
from tracecat.workspace_sync.adapters.base import (
    FlatManifestAdapter,
    ImportedResource,
    ProjectedResource,
    ResourceProjection,
    SyncMappingService,
)
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    EVENT_SOURCE_ROOT,
    AwsSnsManagedSourceSettingsSpec,
    AwsSnsSourceSettingsSpec,
    EventSourceResourceSpec,
    ObjectStorageTriggerSettingsSpec,
    WorkspaceSpec,
)
from tracecat.workspace_sync.types import PathsByType

_PAGE_SIZE = 100

type _ErrorType = Literal["conflict", "validation", "dependency"]

type _EventSourceDiagnosticCode = Literal[
    "event_source_kind_changed",
    "event_source_limit_reached",
    "event_source_not_pulled",
    "event_source_region_changed",
    "event_source_setup_required",
    "event_source_topic_in_use",
]


class _EventSourceDiagnosticDetails(TypedDict):
    """Structured diagnostic details for event source pull checks."""

    code: _EventSourceDiagnosticCode
    event_source: str
    kind: str


class _TriggerNotPulledDetails(TypedDict):
    """Structured diagnostic details for an object storage trigger skipped on pull."""

    code: Literal["trigger_not_pulled"]
    trigger: str


@dataclass(frozen=True, slots=True)
class EventSourceCheck:
    """What a commit's event sources mean for this workspace, found before a pull."""

    errors: list[PullDiagnostic]
    """Sources the service would refuse: the pull is blocked."""
    warnings: list[PullDiagnostic]
    """Steps in AWS the user takes after the pull, one per source that needs one."""


@dataclass(frozen=True, slots=True)
class _LocalSource:
    id: uuid.UUID
    kind: EventSourceKind
    config: EventSourceConfigRead


class EventSourceAdapter(FlatManifestAdapter):
    """Sync adapter for event sources.

    A source's Git identity is a UUID, minted from its own row id on first
    push, because source names are not unique. Its file is named after its
    name. Managed rollouts carry no event sources.
    """

    resource_type = SyncResourceType.EVENT_SOURCE
    spec_attr = "event_sources"
    model = EventSourceResourceSpec
    read_scope = "trigger:read"
    create_scope = "trigger:create"
    update_scope = "trigger:update"
    required_entitlements = frozenset({Entitlement.OBJECT_TRIGGERS})
    root = EVENT_SOURCE_ROOT

    def pull_entitlements(self, spec: WorkspaceSpec) -> frozenset[Entitlement]:
        """None: a pull without ``object_triggers`` skips event sources
        (``without_unavailable_sources``) instead of being refused."""
        del spec
        return frozenset()

    async def project(
        self, workspace_service: SyncMappingService
    ) -> ResourceProjection:
        """Project every live event source into specs."""
        if workspace_service.is_managed_writer:
            return ResourceProjection(specs={}, resources=[])
        sources = await _list_sources(_service(workspace_service))
        if not sources:
            return ResourceProjection(specs={}, resources=[])
        mapped = await self.source_ids_by_local_id(workspace_service)
        specs: dict[str, BaseModel] = {}
        resources: list[ProjectedResource] = []
        for source in sources:
            source_id = mapped.get(source.id) or str(source.id)
            specs[source_id] = EventSourceResourceSpec(
                id=source_id,
                name=source.name,
                kind=source.kind,
                status=source.status,
                settings=_settings_spec(source.config),
            )
            resources.append(self.projected_resource(source_id, source.id))
        return ResourceProjection(specs=specs, resources=resources)

    async def check(
        self,
        workspace_service: SyncMappingService,
        spec: WorkspaceSpec,
        *,
        paths: PathsByType,
    ) -> EventSourceCheck:
        """Find the sources the service would refuse, and the AWS steps the
        user takes after the pull.

        A pull that creates a source, or moves an existing one to another
        topic or bucket, leaves a step in AWS: the new endpoint URL or topic
        is only made at apply. The service refuses a second source for one
        topic, a change of kind, and a managed source moving region.
        """
        errors: list[PullDiagnostic] = []
        warnings: list[PullDiagnostic] = []
        topics: dict[str, str] = {}
        managed_count: int | None = None
        locals_ = await self._local_sources(workspace_service, spec)
        for source_id, source in sorted(spec.event_sources.items()):
            path = self.path_in(paths, source_id)
            config = source.source_config()
            local = locals_[source_id]
            if (error := _refusal(path, source_id, source, config, local)) is not None:
                errors.append(error)
                continue
            if isinstance(config, AwsSnsSourceConfig):
                if (other := topics.get(config.topic_arn)) is not None:
                    errors.append(
                        _diagnostic(
                            path,
                            source,
                            "event_source_topic_in_use",
                            f"Event source {source.name!r} reads SNS topic "
                            f"{config.topic_arn!r}, as event source {other!r} in "
                            "this commit does. A workspace has one source per topic.",
                            source_id,
                            error_type="conflict",
                        )
                    )
                    continue
                topics[config.topic_arn] = source.name
                holder = await _topic_holder(workspace_service, config.topic_arn)
                if holder is not None and (local is None or holder != local.id):
                    errors.append(
                        _diagnostic(
                            path,
                            source,
                            "event_source_topic_in_use",
                            f"Event source {source.name!r} reads SNS topic "
                            f"{config.topic_arn!r}, which another event source in "
                            "this workspace already reads.",
                            source_id,
                            error_type="conflict",
                        )
                    )
                    continue
            if local is None and isinstance(config, AwsSnsManagedSourceConfig):
                if managed_count is None:
                    managed_count = await _managed_source_count(workspace_service)
                managed_count += 1
                if managed_count > (
                    cap := app_config.TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE
                ):
                    errors.append(
                        _diagnostic(
                            path,
                            source,
                            "event_source_limit_reached",
                            f"Event source {source.name!r} would pass this "
                            f"workspace's limit of {cap} managed SNS event "
                            "sources. Delete an unused managed source first.",
                            source_id,
                            error_type="conflict",
                        )
                    )
                    continue
            if local is None or _moves_feed(config, local.config):
                warnings.append(_setup_step(path, source_id, source, config))
        return EventSourceCheck(errors=errors, warnings=warnings)

    async def import_specs(
        self,
        workspace_service: SyncMappingService,
        workspace_spec: WorkspaceSpec,
    ) -> list[ImportedResource]:
        """Create or update each event source through the trigger service."""
        if workspace_service.is_managed_writer or not workspace_spec.event_sources:
            return []
        service = _service(workspace_service)
        imported: list[ImportedResource] = []
        locals_ = await self._local_sources(workspace_service, workspace_spec)
        for source_id, spec in sorted(workspace_spec.event_sources.items()):
            config = spec.source_config()
            local = locals_[source_id]
            if local is None:
                source = await service.create_event_source(
                    EventSourceCreate(
                        name=spec.name, config=config, status=spec.status
                    ),
                    commit=False,
                )
                imported.append(self.imported_resource(source_id, source.id))
                continue
            current = await service.get_event_source(local.id)
            update = EventSourceUpdate(
                name=spec.name if spec.name != current.name else None,
                config=None if _same_input(config, local.config) else config,
                status=spec.status if spec.status != current.status else None,
            )
            # Only what changes, so an unchanged source is not written.
            if (
                update.name is not None
                or update.config is not None
                or update.status is not None
            ):
                await service.update_event_source(local.id, update, commit=False)
            imported.append(self.imported_resource(source_id, local.id))
        return imported

    async def local_source_id(
        self, workspace_service: SyncMappingService, source_id: str
    ) -> uuid.UUID | None:
        """The workspace's live event source this pull imported for ``source_id``.

        Resolved through the sync mapping only, which the pull writes before
        it imports triggers.
        """
        mapped = await self.local_id_for_source_id(workspace_service, source_id)
        if mapped is None:
            return None
        return await workspace_service.session.scalar(
            select(EventSource.id).where(
                *_live(workspace_service), EventSource.id == mapped
            )
        )

    async def _local_sources(
        self, workspace_service: SyncMappingService, spec: WorkspaceSpec
    ) -> dict[str, _LocalSource | None]:
        """Find the workspace's source for each source in ``spec``.

        A source resolves, in order of precedence across the whole commit:
        through its sync mapping; to the source whose own id is its Git id
        (the id a first push mints, before any mapping exists); for a
        bring-your-own source, to the source that already reads its topic, as
        a workspace has one per topic. The last two skip a source already
        synced under another Git id, and every source is taken at most once,
        so two files never land on one source.
        """
        if not spec.event_sources:
            return {}
        resolved: dict[str, uuid.UUID] = {}
        for source_id in spec.event_sources:
            mapped_id = await self.local_id_for_source_id(workspace_service, source_id)
            # A mapping to a deleted source resolves nothing: the file may
            # take a source recreated for its topic, or create one.
            if (
                mapped_id is not None
                and await _live_source_id(workspace_service, mapped_id) is not None
            ):
                resolved[source_id] = mapped_id
        taken = set(await self.source_ids_by_local_id(workspace_service))
        taken.update(resolved.values())
        for source_id in sorted(spec.event_sources):
            own_id = uuid.UUID(source_id)
            if source_id in resolved or own_id in taken:
                continue
            if await _live_source_id(workspace_service, own_id) is not None:
                resolved[source_id] = own_id
                taken.add(own_id)
        for source_id, source in sorted(spec.event_sources.items()):
            config = source.source_config()
            if source_id in resolved or not isinstance(config, AwsSnsSourceConfig):
                continue
            holder = await _topic_holder(workspace_service, config.topic_arn)
            if holder is not None and holder not in taken:
                resolved[source_id] = holder
                taken.add(holder)
        result: dict[str, _LocalSource | None] = {}
        for source_id in spec.event_sources:
            local_id = resolved.get(source_id)
            result[source_id] = (
                None
                if local_id is None
                else await _read_local(workspace_service, local_id)
            )
        return result


def without_unavailable_sources(
    spec: WorkspaceSpec,
    paths: PathsByType,
    *,
    entitled: bool,
    managed_sns: ManagedSnsSettingsRead,
) -> tuple[WorkspaceSpec, list[PullDiagnostic]]:
    """Drop the event sources and object storage triggers this pull can't create.

    Without the ``object_triggers`` entitlement, every source and object
    storage trigger. Otherwise, each managed source this deployment can't
    provision (managed SNS off, or its region not allowed), and the object
    storage triggers that read it. Each dropped resource is listed, so the
    pull goes ahead and the user knows what it left out; a later pull brings
    them in once they can be created.
    """
    sources = spec.event_sources
    object_triggers = [
        (source_id, trigger, trigger.settings)
        for source_id, trigger in sorted(spec.triggers.items())
        if isinstance(trigger.settings, ObjectStorageTriggerSettingsSpec)
    ]
    if not sources and not object_triggers:
        return spec, []
    warnings: list[PullDiagnostic] = []
    dropped_sources: dict[str, str] = {}
    for source_id, source in sorted(sources.items()):
        reason = _unavailable(source, managed_sns) if entitled else _NOT_ENTITLED
        if reason is None:
            continue
        dropped_sources[source_id] = source.name
        warnings.append(
            _diagnostic(
                paths[SyncResourceType.EVENT_SOURCE][source_id],
                source,
                "event_source_not_pulled",
                f"Event source {source.name!r} was not pulled: {reason}",
                source_id,
                error_type="validation",
            )
        )
    dropped_triggers: set[str] = set()
    for source_id, trigger, settings in object_triggers:
        if not entitled:
            reason = _NOT_ENTITLED
        elif (source_name := dropped_sources.get(settings.source)) is not None:
            reason = f"its event source {source_name!r} was not pulled."
        else:
            continue
        dropped_triggers.add(source_id)
        details: _TriggerNotPulledDetails = {
            "code": "trigger_not_pulled",
            "trigger": source_id,
        }
        warnings.append(
            PullDiagnostic(
                workflow_path=paths[SyncResourceType.TRIGGER][source_id],
                workflow_title=trigger.name,
                error_type="validation" if not entitled else "dependency",
                message=f"Trigger {trigger.name!r} was not pulled: {reason}",
                details=dict(details),
            )
        )
    kept = spec.model_copy(
        update={
            "event_sources": {
                source_id: source
                for source_id, source in sources.items()
                if source_id not in dropped_sources
            },
            "triggers": {
                source_id: trigger
                for source_id, trigger in spec.triggers.items()
                if source_id not in dropped_triggers
            },
        }
    )
    return kept, warnings


_NOT_ENTITLED = (
    "this organization's plan does not include object storage triggers. "
    "A later pull brings it in once the plan does."
)


def _unavailable(
    source: EventSourceResourceSpec, managed_sns: ManagedSnsSettingsRead
) -> str | None:
    """Why this deployment can't create the source, or ``None`` if it can.

    The same conditions ``TriggersService.create_event_source`` refuses.
    """
    if not isinstance(source.settings, AwsSnsManagedSourceSettingsSpec):
        return None
    if not managed_sns.enabled:
        return "managed SNS sources are not enabled on this deployment."
    if source.settings.region not in managed_sns.allowed_regions:
        return (
            f"region {source.settings.region!r} is not enabled for managed SNS "
            "sources on this deployment."
        )
    return None


def _service(workspace_service: SyncMappingService) -> TriggersService:
    return TriggersService(workspace_service.session, role=workspace_service.role)


def _live(workspace_service: SyncMappingService) -> tuple[ColumnElement[bool], ...]:
    """Filters for the workspace's live sources, as the service reads them."""
    return (
        EventSource.workspace_id == workspace_service.workspace_id,
        EventSource.deleted_at.is_(None),
        EventSource.provisioning_status != ProvisioningStatus.DELETING.value,
    )


async def _list_sources(service: TriggersService) -> list[EventSourceRead]:
    sources: list[EventSourceRead] = []
    cursor: str | None = None
    while True:
        page = await service.list_event_sources(
            PageParams(limit=_PAGE_SIZE, cursor=cursor)
        )
        sources.extend(page.items)
        if not page.has_more or page.next_cursor is None:
            return sources
        cursor = page.next_cursor


async def _topic_holder(
    workspace_service: SyncMappingService, topic_arn: str
) -> uuid.UUID | None:
    """The workspace's live bring-your-own source reading ``topic_arn``."""
    return await workspace_service.session.scalar(
        select(EventSource.id)
        .where(
            *_live(workspace_service),
            EventSource.kind == EventSourceKind.AWS_SNS.value,
            EventSource.config["topic_arn"].astext == topic_arn,
        )
        .limit(1)
    )


async def _managed_source_count(workspace_service: SyncMappingService) -> int:
    """Managed sources the workspace has made, deleted ones included, as the
    service counts them against its cap."""
    return (
        await workspace_service.session.scalar(
            with_deleted(
                select(func.count())
                .select_from(EventSource)
                .where(
                    EventSource.workspace_id == workspace_service.workspace_id,
                    EventSource.kind == EventSourceKind.AWS_SNS_MANAGED.value,
                )
            )
        )
        or 0
    )


async def _live_source_id(
    workspace_service: SyncMappingService, source_id: uuid.UUID
) -> uuid.UUID | None:
    return await workspace_service.session.scalar(
        select(EventSource.id).where(
            *_live(workspace_service), EventSource.id == source_id
        )
    )


async def _read_local(
    workspace_service: SyncMappingService, source_id: uuid.UUID
) -> _LocalSource | None:
    source = await workspace_service.session.scalar(
        select(EventSource).where(
            *_live(workspace_service), EventSource.id == source_id
        )
    )
    if source is None:
        return None
    read = read_event_source(source, workspace_service.role)
    return _LocalSource(id=read.id, kind=read.kind, config=read.config)


def _settings_spec(
    config: EventSourceConfigRead,
) -> AwsSnsSourceSettingsSpec | AwsSnsManagedSourceSettingsSpec:
    """The user's choices only: a managed source's topic ARN stays local."""
    match config:
        case AwsSnsSourceConfig():
            return AwsSnsSourceSettingsSpec(
                topic_arn=config.topic_arn, bucket=config.bucket
            )
        case AwsSnsManagedSourceConfigRead():
            return AwsSnsManagedSourceSettingsSpec(
                bucket=config.bucket,
                aws_account_id=config.aws_account_id,
                region=config.region,
            )


def _same_input(new: EventSourceConfig, current: EventSourceConfigRead) -> bool:
    """Whether ``new`` sets what ``current`` already has, so nothing is written."""
    match new, current:
        case AwsSnsSourceConfig(), AwsSnsSourceConfig():
            return new == current
        case AwsSnsManagedSourceConfig(), AwsSnsManagedSourceConfigRead():
            return (
                new.bucket == current.bucket
                and new.aws_account_id == current.aws_account_id
                and new.region == current.region
            )
        case _:
            return False


def _moves_feed(new: EventSourceConfig, current: EventSourceConfigRead) -> bool:
    """Whether the update points the source at another topic or bucket, which
    the user then has to wire up in AWS again."""
    match new, current:
        case AwsSnsSourceConfig(), AwsSnsSourceConfig():
            return new.topic_arn != current.topic_arn
        case AwsSnsManagedSourceConfig(), AwsSnsManagedSourceConfigRead():
            return (new.bucket, new.aws_account_id) != (
                current.bucket,
                current.aws_account_id,
            )
        case _:
            return False


def _refusal(
    path: str,
    source_id: str,
    source: EventSourceResourceSpec,
    config: EventSourceConfig,
    local: _LocalSource | None,
) -> PullDiagnostic | None:
    """An update the service refuses: a change of kind, or of managed region."""
    if local is None:
        return None
    if local.kind != source.kind:
        return _diagnostic(
            path,
            source,
            "event_source_kind_changed",
            f"Event source {source.name!r} is a {source.kind.value} source in this "
            f"commit and a {local.kind.value} source in this workspace. A "
            "source's kind cannot change.",
            source_id,
            error_type="conflict",
        )
    if (
        isinstance(config, AwsSnsManagedSourceConfig)
        and isinstance(local.config, AwsSnsManagedSourceConfigRead)
        and config.region != local.config.region
    ):
        return _diagnostic(
            path,
            source,
            "event_source_region_changed",
            f"Event source {source.name!r} is in region {config.region!r} in this "
            f"commit and {local.config.region!r} in this workspace. A managed "
            "source's region cannot change.",
            source_id,
            error_type="conflict",
        )
    return None


def _setup_step(
    path: str,
    source_id: str,
    source: EventSourceResourceSpec,
    config: EventSourceConfig,
) -> PullDiagnostic:
    """The step in AWS that connects a source this pull creates or moves."""
    match config:
        case AwsSnsSourceConfig():
            message = (
                f"Event source {source.name!r} gets its own endpoint URL in this "
                "workspace. After the pull, copy it from the source in Triggers "
                f"and subscribe it to SNS topic {config.topic_arn!r}."
            )
        case AwsSnsManagedSourceConfig():
            message = (
                f"Event source {source.name!r} gets its own SNS topic in this "
                "workspace. After the pull, once the source in Triggers shows "
                f"the topic as ready, point the S3 event notifications of bucket "
                f"{config.bucket!r} (account {config.aws_account_id}) at its "
                "topic ARN."
            )
    return _diagnostic(
        path,
        source,
        "event_source_setup_required",
        message,
        source_id,
        error_type="dependency",
    )


def _diagnostic(
    path: str,
    source: EventSourceResourceSpec,
    code: _EventSourceDiagnosticCode,
    message: str,
    source_id: str,
    *,
    error_type: _ErrorType,
) -> PullDiagnostic:
    details: _EventSourceDiagnosticDetails = {
        "code": code,
        "event_source": source_id,
        "kind": source.kind.value,
    }
    return PullDiagnostic(
        workflow_path=path,
        workflow_title=source.name,
        error_type=error_type,
        message=message,
        details=dict(details),
    )


__all__ = ["EventSourceAdapter", "EventSourceCheck", "without_unavailable_sources"]
