"""Tests for TriggersService: event sources, triggers and bindings."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db import locks as db_locks
from tracecat.db.models import (
    AgentPreset,
    EventOutbox,
    EventSource,
    ObjectStorageTrigger,
    Trigger,
    TriggerBinding,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.db.soft_delete import with_deleted
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import ScopeDeniedError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams, PaginationError
from tracecat.triggers import service as triggers_service
from tracecat.triggers.enums import (
    EventSourceKind,
    ProvisioningStatus,
    SubscriptionStatus,
    TriggerBindingHealth,
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    AwsSnsSourceConfig,
    EventSourceCreate,
    EventSourceUpdate,
    ObjectStorageTriggerConfig,
    ObjectStorageTriggerConfigRead,
    TriggerBindingCreate,
    TriggerBindingUpdate,
    TriggerCreate,
    TriggerOrderBy,
    TriggerSortDirection,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService, read_event_source
from tracecat.triggers.types import build_occurrence_key

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

TOPIC = "arn:aws:sns:us-east-1:123456789012:bucket-events"


def _sns(topic: str = TOPIC, bucket: str | None = None) -> AwsSnsSourceConfig:
    return AwsSnsSourceConfig(
        kind=EventSourceKind.AWS_SNS, topic_arn=topic, bucket=bucket
    )


@pytest.fixture(autouse=True)
def entitled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the org object storage triggers; the service checks each kind's."""

    async def _entitled(self: TriggersService, entitlement: object) -> bool:
        return True

    monkeypatch.setattr(TriggersService, "has_entitlement", _entitled)


@pytest.fixture
def service(session: AsyncSession, svc_role: Role) -> TriggersService:
    return TriggersService(session, svc_role)


@pytest.fixture
async def other_service(
    session: AsyncSession, svc_workspace: Workspace
) -> TriggersService:
    """The same organization, another workspace."""
    other = Workspace(name="other", organization_id=svc_workspace.organization_id)
    session.add(other)
    await session.commit()
    role = Role(
        type="user",
        workspace_id=other.id,
        organization_id=other.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )
    return TriggersService(session, role)


@pytest.fixture
async def workflow(session: AsyncSession, svc_workspace: Workspace) -> Workflow:
    workflow = Workflow(
        workspace_id=svc_workspace.id, title="On upload", description=""
    )
    session.add(workflow)
    await session.commit()
    return workflow


@pytest.fixture
async def preset(session: AsyncSession, svc_workspace: Workspace) -> AgentPreset:
    preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.commit()
    return preset


def _os(config: object) -> ObjectStorageTriggerConfigRead:
    """Narrow a read config to the object storage kind."""
    assert isinstance(config, ObjectStorageTriggerConfigRead)
    return config


async def _trigger(service: TriggersService, prefix: str = "") -> uuid.UUID:
    source = await service.create_event_source(
        EventSourceCreate(name="bucket", config=_sns(f"{TOPIC}-{uuid.uuid4().hex}"))
    )
    trigger = await service.create_trigger(
        TriggerCreate(
            name="uploads",
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE, source_id=source.id, key_prefix=prefix
            ),
        )
    )
    return trigger.id


# ----- Event sources -----


async def test_create_event_source_gives_a_stable_unguessable_url(
    service: TriggersService,
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="bucket", config=_sns())
    )
    read = read_event_source(source, service.role)

    assert read.status is TriggerStatus.OFFLINE
    assert read.provisioning_status is ProvisioningStatus.READY
    assert read.provisioning_error is None
    assert read.subscription_status is SubscriptionStatus.PENDING
    assert read.config == _sns()
    assert len(source.endpoint_token) >= 43
    assert read.endpoint_url is not None
    assert read.endpoint_url.endswith(f"/ingest/sns/{source.endpoint_token}")

    renamed = await service.update_event_source(
        source.id, EventSourceUpdate(name="renamed", status=TriggerStatus.ONLINE)
    )
    assert read_event_source(renamed, service.role).endpoint_url == read.endpoint_url

    # A viewer sees the source and its provisioning status, but not the URL
    # that reaches its ingest endpoint, the subscription ARN, or raw
    # provisioning errors.
    source.subscription_ref = f"{TOPIC}:sub"
    source.provisioning_status = ProvisioningStatus.FAILED.value
    source.provisioning_error = "Provisioning failed in target region"
    admin_read = read_event_source(source, service.role)
    assert admin_read.subscription_ref == f"{TOPIC}:sub"
    assert admin_read.provisioning_status is ProvisioningStatus.FAILED
    assert admin_read.provisioning_error == "Provisioning failed in target region"
    viewer = service.role.model_copy(update={"scopes": frozenset({"trigger:read"})})
    viewer_read = read_event_source(source, viewer)
    assert viewer_read.endpoint_url is None
    assert viewer_read.subscription_ref is None
    assert viewer_read.provisioning_status is ProvisioningStatus.FAILED
    assert viewer_read.provisioning_error is None


async def test_one_source_per_topic_per_workspace(
    service: TriggersService, other_service: TriggersService
) -> None:
    await service.create_event_source(EventSourceCreate(name="a", config=_sns()))
    # Another workspace may subscribe to the same topic.
    await other_service.create_event_source(EventSourceCreate(name="a", config=_sns()))

    with pytest.raises(TriggerError) as exc:
        await service.create_event_source(EventSourceCreate(name="b", config=_sns()))
    assert exc.value.code is TriggerErrorCode.CONFLICT


async def test_changing_the_topic_resets_the_subscription(
    service: TriggersService,
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="bucket", config=_sns())
    )
    source.subscription_status = SubscriptionStatus.CONFIRMED.value
    source.subscription_ref = f"{TOPIC}:sub"
    await service.session.commit()

    same = await service.update_event_source(
        source.id, EventSourceUpdate(config=_sns())
    )
    assert same.subscription_status == SubscriptionStatus.CONFIRMED

    moved = await service.update_event_source(
        source.id, EventSourceUpdate(config=_sns(f"{TOPIC}-2"))
    )
    assert moved.subscription_status == SubscriptionStatus.PENDING
    assert moved.subscription_ref is None
    assert moved.config == {"topic_arn": f"{TOPIC}-2"}


@pytest.mark.parametrize(
    ("given", "saved"),
    [
        ("my-bucket", "my-bucket"),
        ("  logs.example-1  ", "logs.example-1"),
        ("arn:aws:s3:::my-bucket", "my-bucket"),
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_bucket_pin_takes_a_name_or_arn(given: str | None, saved: str | None) -> None:
    assert _sns(bucket=given).bucket == saved


@pytest.mark.parametrize(
    "given",
    [
        "My-Bucket",
        "ab",
        "a" * 64,
        "-bucket",
        "bucket-",
        "bucket/key",
        "arn:aws:s3:::my-bucket/key",
        "arn:aws:s3:us-east-1:123456789012:my-bucket",
        "arn:aws:sns:us-east-1:123456789012:my-bucket",
        "arn:aws:s3:::Bad_Bucket",
        "a..b",
        "192.168.5.4",
        "xn--bucket",
        "my-bucket-s3alias",
        "my-bucket--ol-s3",
    ],
)
def test_bucket_pin_refuses_what_is_not_a_bucket(given: str) -> None:
    with pytest.raises(ValueError):
        _sns(bucket=given)


def test_bucket_arn_must_be_in_the_topic_partition() -> None:
    """Names are unique per partition, so a name saved from another
    partition's ARN would match a different bucket."""
    gov_topic = "arn:aws-us-gov:sns:us-gov-west-1:123456789012:bucket-events"
    cn_topic = "arn:aws-cn:sns:cn-north-1:123456789012:bucket-events"

    assert _sns(gov_topic, "arn:aws-us-gov:s3:::my-bucket").bucket == "my-bucket"
    assert _sns(cn_topic, "arn:aws-cn:s3:::my-bucket").bucket == "my-bucket"
    for topic, bucket in [
        (TOPIC, "arn:aws-cn:s3:::my-bucket"),
        (TOPIC, "arn:aws-us-gov:s3:::my-bucket"),
        (cn_topic, "arn:aws:s3:::my-bucket"),
    ]:
        with pytest.raises(ValueError, match="another AWS partition"):
            _sns(topic, bucket)


async def test_bucket_pin_is_set_shown_and_cleared(service: TriggersService) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="bucket", config=_sns(bucket="arn:aws:s3:::my-bucket"))
    )
    assert source.config == {"topic_arn": TOPIC, "bucket": "my-bucket"}
    assert read_event_source(source, service.role).config == _sns(bucket="my-bucket")
    source.subscription_status = SubscriptionStatus.CONFIRMED.value
    source.subscription_ref = f"{TOPIC}:sub"
    await service.session.commit()

    # The pin narrows the feed; the subscription to the topic stays.
    moved = await service.update_event_source(
        source.id, EventSourceUpdate(config=_sns(bucket="other-bucket"))
    )
    assert moved.config == {"topic_arn": TOPIC, "bucket": "other-bucket"}
    assert moved.subscription_status == SubscriptionStatus.CONFIRMED

    cleared = await service.update_event_source(
        source.id, EventSourceUpdate(config=_sns())
    )
    # Stored as a source that never had a pin.
    assert cleared.config == {"topic_arn": TOPIC}
    assert cleared.subscription_status == SubscriptionStatus.CONFIRMED
    assert read_event_source(cleared, service.role).config.bucket is None


async def test_list_event_sources_pages_newest_first(service: TriggersService) -> None:
    for i in range(3):
        await service.create_event_source(
            EventSourceCreate(name=f"s{i}", config=_sns(f"{TOPIC}-{i}"))
        )

    first = await service.list_event_sources(PageParams(limit=2))
    second = await service.list_event_sources(
        PageParams(limit=2, cursor=first.next_cursor)
    )

    assert [s.name for s in first.items] == ["s2", "s1"]
    assert [s.name for s in second.items] == ["s0"]


async def test_delete_event_source_refused_while_triggers_are_bound(
    service: TriggersService,
    session: AsyncSession,
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="bucket", config=_sns())
    )
    other_source = await service.create_event_source(
        EventSourceCreate(name="other-bucket", config=_sns(f"{TOPIC}-other"))
    )
    trigger_1 = await service.create_trigger(
        TriggerCreate(
            name="uploads-1",
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE, source_id=source.id, key_prefix="a/"
            ),
        )
    )
    trigger_2 = await service.create_trigger(
        TriggerCreate(
            name="uploads-2",
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE, source_id=source.id, key_prefix="b/"
            ),
        )
    )

    with pytest.raises(TriggerError) as exc:
        await service.delete_event_source(source.id)
    assert exc.value.code is TriggerErrorCode.CONFLICT
    assert "2 triggers use it" in str(exc.value)

    # Removing one trigger still leaves one bound.
    await service.delete_trigger(trigger_1.id)
    with pytest.raises(TriggerError) as exc:
        await service.delete_event_source(source.id)
    assert exc.value.code is TriggerErrorCode.CONFLICT
    assert "1 trigger uses it" in str(exc.value)

    # Repointing the last trigger frees the source for deletion.
    await service.update_trigger(
        trigger_2.id,
        TriggerUpdate(
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE,
                source_id=other_source.id,
                key_prefix="b/",
            )
        ),
    )
    await service.delete_event_source(source.id)

    with pytest.raises(TriggerError) as exc:
        await service.get_event_source(source.id)
    assert exc.value.code is TriggerErrorCode.NOT_FOUND
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == source.id))
        )
        is None
    )
    # Hard delete for aws_sns lets the workspace register the same topic again.
    recreated = await service.create_event_source(
        EventSourceCreate(name="bucket-again", config=_sns())
    )
    assert recreated.id != source.id


async def test_delete_event_source_clears_queued_and_stopped_outbox_rows(
    service: TriggersService,
    session: AsyncSession,
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="bucket", config=_sns())
    )
    survivor = await service.create_event_source(
        EventSourceCreate(name="survivor", config=_sns(f"{TOPIC}-survivor"))
    )
    queued_row = EventOutbox(
        workspace_id=source.workspace_id,
        kind=TriggerKind.OBJECT_STORAGE.value,
        source_id=source.id,
        occurrence_key="1" * 64,
        payload={"bucket": "b", "key": "queued.json"},
    )
    stopped_row = EventOutbox(
        workspace_id=source.workspace_id,
        kind=TriggerKind.OBJECT_STORAGE.value,
        source_id=source.id,
        occurrence_key="2" * 64,
        payload={"bucket": "b", "key": "stopped.json"},
        next_attempt_at=None,
        attempts=5,
        last_error="exhausted",
    )
    survivor_row = EventOutbox(
        workspace_id=survivor.workspace_id,
        kind=TriggerKind.OBJECT_STORAGE.value,
        source_id=survivor.id,
        occurrence_key="3" * 64,
        payload={"bucket": "b", "key": "keep.json"},
    )
    session.add_all([queued_row, stopped_row, survivor_row])
    await session.commit()

    await service.delete_event_source(source.id)

    remaining = (
        await session.scalars(
            select(EventOutbox.occurrence_key).where(
                EventOutbox.workspace_id == source.workspace_id
            )
        )
    ).all()
    assert remaining == ["3" * 64]


async def test_delete_event_source_async_teardown_soft_deletes_and_clears_outbox(
    service: TriggersService,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(
            name="managed-like", config=_sns(), status=TriggerStatus.ONLINE
        )
    )
    source_id = source.id
    session.add_all(
        [
            EventOutbox(
                workspace_id=source.workspace_id,
                kind=TriggerKind.OBJECT_STORAGE.value,
                source_id=source_id,
                occurrence_key="a" * 64,
                payload={"bucket": "b", "key": "queued.json"},
            ),
            EventOutbox(
                workspace_id=source.workspace_id,
                kind=TriggerKind.OBJECT_STORAGE.value,
                source_id=source_id,
                occurrence_key="b" * 64,
                payload={"bucket": "b", "key": "stopped.json"},
                next_attempt_at=None,
                attempts=5,
                last_error="exhausted",
            ),
        ]
    )
    await session.commit()

    monkeypatch.setattr(triggers_service, "_requires_async_teardown", lambda _: True)
    await service.delete_event_source(source_id)

    # Hidden from normal reads, lists, deletes, and trigger creation.
    assert (await service.list_event_sources(PageParams())).items == []
    with pytest.raises(TriggerError) as exc:
        await service.get_event_source(source_id)
    assert exc.value.code is TriggerErrorCode.NOT_FOUND
    with pytest.raises(TriggerError) as exc:
        await service.delete_event_source(source_id)
    assert exc.value.code is TriggerErrorCode.NOT_FOUND
    with pytest.raises(TriggerError) as exc:
        await service.create_trigger(
            TriggerCreate(
                name="late",
                config=ObjectStorageTriggerConfig(
                    kind=TriggerKind.OBJECT_STORAGE, source_id=source_id
                ),
            )
        )
    assert exc.value.code is TriggerErrorCode.NOT_FOUND

    # Outbox rows are gone, while the tombstone remains for the async reconciler.
    assert (
        await session.scalars(
            select(EventOutbox.id).where(EventOutbox.source_id == source_id)
        )
    ).all() == []
    tombstone = await session.scalar(
        with_deleted(select(EventSource).where(EventSource.id == source_id))
    )
    assert tombstone is not None
    assert tombstone.deleted_at is not None
    assert tombstone.status == TriggerStatus.OFFLINE.value
    assert tombstone.provisioning_status == ProvisioningStatus.DELETING.value
    assert tombstone.provisioning_error is None


async def test_delete_event_source_is_workspace_scoped_and_checks_existence(
    service: TriggersService, other_service: TriggersService
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="mine", config=_sns())
    )

    with pytest.raises(TriggerError) as exc:
        await other_service.delete_event_source(source.id)
    assert exc.value.code is TriggerErrorCode.NOT_FOUND

    with pytest.raises(TriggerError) as exc:
        await service.delete_event_source(uuid.uuid4())
    assert exc.value.code is TriggerErrorCode.NOT_FOUND

    # Original source is untouched.
    assert (await service.get_event_source(source.id)).id == source.id


# ----- Triggers -----


async def test_trigger_header_and_settings_round_trip(
    service: TriggersService, session: AsyncSession
) -> None:
    trigger_id = await _trigger(service, prefix="incoming/")

    header = await session.scalar(select(Trigger).where(Trigger.id == trigger_id))
    settings = await session.get(ObjectStorageTrigger, trigger_id)
    assert header is not None and settings is not None
    assert header.kind == TriggerKind.OBJECT_STORAGE
    assert settings.key_prefix == "incoming/"

    read = await service.get_trigger(trigger_id)
    assert read.kind is TriggerKind.OBJECT_STORAGE
    assert read.config == ObjectStorageTriggerConfigRead(
        kind=TriggerKind.OBJECT_STORAGE,
        source_id=settings.source_id,
        source_name="bucket",
        key_prefix="incoming/",
    )
    assert read.status is TriggerStatus.OFFLINE
    assert read.bindings == []

    await service.update_trigger(
        trigger_id,
        TriggerUpdate(
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE,
                source_id=settings.source_id,
                key_prefix="other/",
            ),
            status=TriggerStatus.ONLINE,
        ),
    )
    updated = await service.get_trigger(trigger_id)
    assert _os(updated.config).key_prefix == "other/"
    assert updated.status is TriggerStatus.ONLINE
    assert updated.updated_at >= read.updated_at


async def test_a_refused_trigger_leaves_no_header(
    service: TriggersService,
    other_service: TriggersService,
    session: AsyncSession,
) -> None:
    """Header and settings are written together or not at all."""
    foreign = await other_service.create_event_source(
        EventSourceCreate(name="theirs", config=_sns())
    )

    with pytest.raises(TriggerError) as exc:
        await service.create_trigger(
            TriggerCreate(
                name="t",
                config=ObjectStorageTriggerConfig(
                    kind=TriggerKind.OBJECT_STORAGE, source_id=foreign.id
                ),
            )
        )
    assert exc.value.code is TriggerErrorCode.NOT_FOUND

    headers = await session.scalars(
        select(Trigger.id).where(Trigger.workspace_id == service.workspace_id)
    )
    assert headers.all() == []
    assert (await service.list_triggers(PageParams())).items == []


async def test_workspaces_cannot_see_or_change_each_others_rows(
    service: TriggersService, other_service: TriggersService
) -> None:
    trigger_id = await _trigger(service)
    source_id = _os((await service.get_trigger(trigger_id)).config).source_id

    for call in (
        other_service.get_trigger(trigger_id),
        other_service.update_trigger(trigger_id, TriggerUpdate(name="x")),
        other_service.delete_trigger(trigger_id),
        other_service.get_event_source(source_id),
        other_service.update_event_source(source_id, EventSourceUpdate(name="x")),
    ):
        with pytest.raises(TriggerError) as exc:
            await call
        assert exc.value.code is TriggerErrorCode.NOT_FOUND

    assert (await other_service.list_triggers(PageParams())).items == []
    assert (await other_service.list_event_sources(PageParams())).items == []
    assert (await service.get_trigger(trigger_id)).name == "uploads"


async def test_delete_trigger_removes_its_bindings(
    service: TriggersService, workflow: Workflow
) -> None:
    trigger_id = await _trigger(service)
    binding = await service.create_binding(
        trigger_id,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(workflow.id),
            )
        ),
    )

    await service.delete_trigger(trigger_id)

    with pytest.raises(TriggerError):
        await service.get_trigger(trigger_id)
    with pytest.raises(TriggerError):
        await service.update_binding(
            trigger_id, binding.id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
        )


# ----- Bindings -----


async def test_bindings_for_both_target_types(
    service: TriggersService, workflow: Workflow, preset: AgentPreset
) -> None:
    trigger_id = await _trigger(service)

    wf = await service.create_binding(
        trigger_id,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(workflow.id).short(),
            )
        ),
    )
    agent = await service.create_binding(
        trigger_id,
        TriggerBindingCreate(
            target=AgentBindingTarget(
                type=TriggerTargetType.AGENT,
                agent_preset_id=preset.id,
                instruction="Summarize the file",
            )
        ),
    )

    read = await service.get_trigger(trigger_id)
    by_type = {b.target_type: b for b in read.bindings}
    assert by_type[TriggerTargetType.WORKFLOW].target_id == workflow.id
    assert by_type[TriggerTargetType.WORKFLOW].target_name == "On upload"
    assert by_type[TriggerTargetType.WORKFLOW].instruction is None
    assert by_type[TriggerTargetType.AGENT].target_id == preset.id
    assert by_type[TriggerTargetType.AGENT].target_name == "Triage"
    assert by_type[TriggerTargetType.AGENT].instruction == "Summarize the file"

    updated = await service.update_binding(
        trigger_id,
        agent.id,
        TriggerBindingUpdate(instruction="Classify", status=TriggerStatus.OFFLINE),
    )
    assert updated.instruction == "Classify"
    assert updated.status == TriggerStatus.OFFLINE

    with pytest.raises(TriggerError) as exc:
        await service.update_binding(
            trigger_id, wf.id, TriggerBindingUpdate(instruction="nope")
        )
    assert exc.value.code is TriggerErrorCode.INVALID

    await service.delete_binding(trigger_id, wf.id)
    assert [b.id for b in (await service.get_trigger(trigger_id)).bindings] == [
        agent.id
    ]


async def test_a_trigger_binds_a_target_once(
    service: TriggersService, workflow: Workflow
) -> None:
    trigger_id = await _trigger(service)
    params = TriggerBindingCreate(
        target=WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow.id)
        )
    )
    await service.create_binding(trigger_id, params)

    with pytest.raises(TriggerError) as exc:
        await service.create_binding(trigger_id, params)
    assert exc.value.code is TriggerErrorCode.CONFLICT


async def test_binding_targets_must_be_in_the_workspace(
    service: TriggersService,
    other_service: TriggersService,
    workflow: Workflow,
    preset: AgentPreset,
    session: AsyncSession,
) -> None:
    trigger_id = await _trigger(other_service)
    for target in (
        WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow.id)
        ),
        AgentBindingTarget(
            type=TriggerTargetType.AGENT, agent_preset_id=preset.id, instruction="i"
        ),
    ):
        with pytest.raises(TriggerError) as exc:
            await other_service.create_binding(
                trigger_id, TriggerBindingCreate(target=target)
            )
        assert exc.value.code is TriggerErrorCode.NOT_FOUND

    # A soft-deleted preset is not a target either.
    own_trigger = await _trigger(service)
    preset.deleted_at = preset.created_at
    await session.commit()
    with pytest.raises(TriggerError) as exc:
        await service.create_binding(
            own_trigger,
            TriggerBindingCreate(
                target=AgentBindingTarget(
                    type=TriggerTargetType.AGENT,
                    agent_preset_id=preset.id,
                    instruction="i",
                )
            ),
        )
    assert exc.value.code is TriggerErrorCode.NOT_FOUND


async def test_list_triggers_filters_and_returns_bindings_in_one_page(
    service: TriggersService, workflow: Workflow, preset: AgentPreset
) -> None:
    to_workflow = await _trigger(service)
    to_agent = await _trigger(service)
    unbound = await _trigger(service)
    await service.create_binding(
        to_workflow,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(workflow.id),
            )
        ),
    )
    await service.create_binding(
        to_agent,
        TriggerBindingCreate(
            target=AgentBindingTarget(
                type=TriggerTargetType.AGENT, agent_preset_id=preset.id, instruction="i"
            )
        ),
    )

    everything = await service.list_triggers(PageParams())
    assert [t.id for t in everything.items] == [unbound, to_agent, to_workflow]
    assert [len(t.bindings) for t in everything.items] == [0, 1, 1]
    assert {_os(t.config).source_name for t in everything.items} == {"bucket"}

    by_workflow = await service.list_triggers(
        PageParams(), workflow_id=WorkflowUUID.new(workflow.id)
    )
    assert [t.id for t in by_workflow.items] == [to_workflow]
    by_agent = await service.list_triggers(PageParams(), agent_preset_id=preset.id)
    assert [t.id for t in by_agent.items] == [to_agent]

    source_id = _os(by_agent.items[0].config).source_id
    by_source = await service.list_triggers(PageParams(), source_id=source_id)
    assert [t.id for t in by_source.items] == [to_agent]
    by_kind = await service.list_triggers(PageParams(), kind=TriggerKind.OBJECT_STORAGE)
    assert len(by_kind.items) == 3


async def test_list_triggers_filters_by_status_and_name(
    service: TriggersService,
) -> None:
    nightly = await _trigger(service)
    literal = await _trigger(service)
    other = await _trigger(service)
    await service.update_trigger(nightly, TriggerUpdate(name="Nightly Uploads"))
    await service.update_trigger(literal, TriggerUpdate(name="Audit 100%_drops"))
    await service.update_trigger(other, TriggerUpdate(name="Reports"))
    await service.update_trigger(nightly, TriggerUpdate(status=TriggerStatus.ONLINE))

    online = await service.list_triggers(PageParams(), status=TriggerStatus.ONLINE)
    assert [t.id for t in online.items] == [nightly]
    offline = await service.list_triggers(PageParams(), status=TriggerStatus.OFFLINE)
    assert [t.id for t in offline.items] == [other, literal]

    by_name = await service.list_triggers(PageParams(), search="nightly up")
    assert [t.id for t in by_name.items] == [nightly]
    # LIKE wildcards in the search are matched literally.
    assert [
        t.id for t in (await service.list_triggers(PageParams(), search="%_")).items
    ] == [literal]
    assert (await service.list_triggers(PageParams(), search="_x")).items == []
    combined = await service.list_triggers(
        PageParams(), status=TriggerStatus.ONLINE, search="reports"
    )
    assert combined.items == []
    # Counts are the workspace's, whatever the filters.
    assert [(c.kind, c.count) for c in combined.counts] == [
        (TriggerKind.OBJECT_STORAGE, 3)
    ]


async def _sort_fixture(
    service: TriggersService, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> dict[str, uuid.UUID]:
    """Five triggers, created in this order, with these names, kinds, statuses.

    The kind is relabeled in the table and settings are read as the first
    trigger's: only the order is under test, and creating each kind for real
    needs its workflow, schedule and webhook.
    """
    rows = [
        ("bravo", TriggerKind.SCHEDULE, TriggerStatus.ONLINE),
        ("Alpha", TriggerKind.WEBHOOK, TriggerStatus.OFFLINE),
        ("charlie", TriggerKind.OBJECT_STORAGE, TriggerStatus.ONLINE),
        ("alpha", TriggerKind.CASE_TRIGGER, TriggerStatus.OFFLINE),
        ("Delta", TriggerKind.SCHEDULE, TriggerStatus.OFFLINE),
    ]
    ids: dict[str, uuid.UUID] = {}
    for name, kind, status in rows:
        trigger_id = await _trigger(service)
        await service.update_trigger(trigger_id, TriggerUpdate(name=name))
        if status is TriggerStatus.ONLINE:
            await service.update_trigger(trigger_id, TriggerUpdate(status=status))
        await session.execute(
            sql_update(Trigger).where(Trigger.id == trigger_id).values(kind=kind.value)
        )
        ids[name] = trigger_id
    await session.commit()
    config = (await service.get_trigger(ids["charlie"])).config

    async def _read_configs(
        triggers: list[Trigger],
    ) -> dict[uuid.UUID, ObjectStorageTriggerConfigRead]:
        return {trigger.id: _os(config) for trigger in triggers}

    monkeypatch.setattr(service, "_read_configs", _read_configs)
    return ids


@pytest.mark.parametrize(
    ("order_by", "sort", "expected"),
    [
        ("created_at", None, ["Delta", "alpha", "charlie", "Alpha", "bravo"]),
        ("created_at", "desc", ["Delta", "alpha", "charlie", "Alpha", "bravo"]),
        ("created_at", "asc", ["bravo", "Alpha", "charlie", "alpha", "Delta"]),
        # Any case; equal names keep newest first in both directions.
        ("name", None, ["alpha", "Alpha", "bravo", "charlie", "Delta"]),
        ("name", "asc", ["alpha", "Alpha", "bravo", "charlie", "Delta"]),
        ("name", "desc", ["Delta", "charlie", "bravo", "alpha", "Alpha"]),
        ("kind", "asc", ["alpha", "charlie", "Delta", "bravo", "Alpha"]),
        ("kind", "desc", ["Alpha", "Delta", "bravo", "charlie", "alpha"]),
        ("status", "asc", ["Delta", "alpha", "Alpha", "charlie", "bravo"]),
        ("status", "desc", ["charlie", "bravo", "Delta", "alpha", "Alpha"]),
    ],
)
async def test_list_triggers_sorts_by_each_field_with_newest_first_ties(
    service: TriggersService,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    order_by: TriggerOrderBy,
    sort: TriggerSortDirection | None,
    expected: list[str],
) -> None:
    ids = await _sort_fixture(service, session, monkeypatch)
    names = {trigger_id: name for name, trigger_id in ids.items()}

    whole = await service.list_triggers(PageParams(), order_by=order_by, sort=sort)
    assert [names[t.id] for t in whole.items] == expected

    # Page by page, the same order without gaps or repeats.
    paged: list[str] = []
    cursor: str | None = None
    while True:
        page = await service.list_triggers(
            PageParams(limit=2, cursor=cursor), order_by=order_by, sort=sort
        )
        paged.extend(names[t.id] for t in page.items)
        if not page.has_more:
            break
        cursor = page.next_cursor
    assert paged == expected


@pytest.mark.parametrize(
    ("order_by", "sort"),
    [("name", "asc"), ("name", "desc"), ("kind", "asc"), ("status", "desc")],
)
async def test_list_triggers_pages_a_sort_with_filters_on(
    service: TriggersService,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    order_by: TriggerOrderBy,
    sort: TriggerSortDirection,
) -> None:
    ids = await _sort_fixture(service, session, monkeypatch)
    names = {trigger_id: name for name, trigger_id in ids.items()}
    offline = TriggerStatus.OFFLINE

    whole = await service.list_triggers(
        PageParams(), order_by=order_by, sort=sort, status=offline, search="a"
    )
    first = await service.list_triggers(
        PageParams(limit=2), order_by=order_by, sort=sort, status=offline, search="a"
    )
    second = await service.list_triggers(
        PageParams(limit=2, cursor=first.next_cursor),
        order_by=order_by,
        sort=sort,
        status=offline,
        search="a",
    )

    assert sorted(names[t.id] for t in whole.items) == ["Alpha", "Delta", "alpha"]
    assert [t.id for t in first.items + second.items] == [t.id for t in whole.items]
    assert first.has_more and not second.has_more


@pytest.mark.parametrize(
    ("order_by", "sort"),
    [("created_at", "asc"), ("name", "asc"), ("name", "desc"), ("kind", "asc")],
)
async def test_list_triggers_refuses_a_cursor_from_another_sort(
    service: TriggersService,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    order_by: TriggerOrderBy,
    sort: TriggerSortDirection,
) -> None:
    await _sort_fixture(service, session, monkeypatch)
    newest = await service.list_triggers(PageParams(limit=2))
    by_status = await service.list_triggers(
        PageParams(limit=2), order_by="status", sort="asc"
    )

    for cursor in (newest.next_cursor, by_status.next_cursor):
        with pytest.raises(PaginationError):
            await service.list_triggers(
                PageParams(limit=2, cursor=cursor), order_by=order_by, sort=sort
            )


async def test_rows_of_a_kind_this_version_does_not_know_are_skipped(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
    workflow: Workflow,
) -> None:
    """A newer version's kind (rolling deploy, rollback) never fails a read."""
    known = await _trigger(service)
    future = Trigger(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        kind="future_kind",
        name="from a newer version",
        status=TriggerStatus.ONLINE.value,
    )
    session.add(future)
    await session.flush()
    binding = TriggerBinding(
        workspace_id=svc_workspace.id,
        trigger_id=future.id,
        target_type=TriggerTargetType.WORKFLOW.value,
        workflow_id=workflow.id,
        status=TriggerStatus.ONLINE.value,
    )
    session.add(binding)
    await session.commit()
    future_id, binding_id, workflow_id = future.id, binding.id, workflow.id

    page = await service.list_triggers(PageParams(limit=1))
    assert [t.id for t in page.items] == [known]
    assert not page.has_more
    by_workflow = await service.list_triggers(
        PageParams(), workflow_id=WorkflowUUID.new(workflow.id)
    )
    assert by_workflow.items == []

    workflow_target = WorkflowBindingTarget(
        type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow.id)
    )
    for call in (
        service.get_trigger(future_id),
        service.update_trigger(future_id, TriggerUpdate(name="x")),
        service.delete_trigger(future_id),
        service.create_binding(future_id, TriggerBindingCreate(target=workflow_target)),
        service.update_binding(
            future_id, binding_id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
        ),
        service.delete_binding(future_id, binding_id),
    ):
        with pytest.raises(TriggerError) as exc:
            await call
        assert exc.value.code is TriggerErrorCode.NOT_FOUND

    # Left as the newer version wrote it.
    stored = await session.execute(
        select(Trigger.name, Trigger.kind, Trigger.status).where(
            Trigger.id == future_id
        )
    )
    assert stored.tuples().all() == [
        ("from a newer version", "future_kind", TriggerStatus.ONLINE.value)
    ]
    kept = await session.execute(
        select(
            TriggerBinding.id, TriggerBinding.workflow_id, TriggerBinding.status
        ).where(TriggerBinding.trigger_id == future_id)
    )
    assert kept.tuples().all() == [
        (binding_id, workflow_id, TriggerStatus.ONLINE.value)
    ]


async def test_making_a_binding_live_needs_the_right_to_run_its_target(
    service: TriggersService,
    session: AsyncSession,
    svc_role: Role,
    workflow: Workflow,
    preset: AgentPreset,
) -> None:
    trigger_id = await _trigger(service)
    agent = await service.create_binding(
        trigger_id,
        TriggerBindingCreate(
            target=AgentBindingTarget(
                type=TriggerTargetType.AGENT, agent_preset_id=preset.id, instruction="i"
            ),
            status=TriggerStatus.OFFLINE,
        ),
    )
    # Configures triggers, may not run workflows or agents.
    configurer = TriggersService(
        session,
        svc_role.model_copy(
            update={
                "scopes": frozenset(
                    {"trigger:read", "trigger:create", "trigger:update"}
                )
            }
        ),
    )

    for target in (
        WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow.id)
        ),
        AgentBindingTarget(
            type=TriggerTargetType.AGENT, agent_preset_id=preset.id, instruction="i"
        ),
    ):
        with pytest.raises(ScopeDeniedError):
            await configurer.create_binding(
                trigger_id, TriggerBindingCreate(target=target)
            )
    for update in (
        TriggerBindingUpdate(status=TriggerStatus.ONLINE),
        TriggerBindingUpdate(instruction="Do something else"),
    ):
        with pytest.raises(ScopeDeniedError):
            await configurer.update_binding(trigger_id, agent.id, update)

    # Switching a binding off stays open to trigger:update alone.
    off = await configurer.update_binding(
        trigger_id, agent.id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
    )
    assert off.status == TriggerStatus.OFFLINE
    assert off.instruction == "i"


async def test_updating_trigger_or_source_with_connected_agent_needs_only_trigger_update(
    service: TriggersService,
    session: AsyncSession,
    svc_role: Role,
    preset: AgentPreset,
) -> None:
    """Once a target is connected, switching the trigger or source on or
    editing it needs only ``trigger:update`` — not the target's execute scope.
    Connecting a target or turning a binding on still requires it."""
    source = await service.create_event_source(
        EventSourceCreate(name="bucket", config=_sns(), status=TriggerStatus.ONLINE)
    )
    config = ObjectStorageTriggerConfig(
        kind=TriggerKind.OBJECT_STORAGE, source_id=source.id
    )
    trigger = await service.create_trigger(TriggerCreate(name="t", config=config))
    await service.create_binding(
        trigger.id,
        TriggerBindingCreate(
            target=AgentBindingTarget(
                type=TriggerTargetType.AGENT, agent_preset_id=preset.id, instruction="i"
            )
        ),
    )
    offline_agent_preset = AgentPreset(
        workspace_id=svc_role.workspace_id,
        name="Other",
        slug=f"other-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add(offline_agent_preset)
    await session.commit()
    offline_binding = await service.create_binding(
        trigger.id,
        TriggerBindingCreate(
            target=AgentBindingTarget(
                type=TriggerTargetType.AGENT,
                agent_preset_id=offline_agent_preset.id,
                instruction="i",
            ),
            status=TriggerStatus.OFFLINE,
        ),
    )
    configurer = TriggersService(
        session,
        svc_role.model_copy(
            update={
                "scopes": frozenset(
                    {"trigger:read", "trigger:create", "trigger:update"}
                )
            }
        ),
    )

    # Switching the trigger online and editing it works without agent:execute.
    online = await configurer.update_trigger(
        trigger.id, TriggerUpdate(status=TriggerStatus.ONLINE)
    )
    assert online.status == TriggerStatus.ONLINE
    edited = await configurer.update_trigger(
        trigger.id,
        TriggerUpdate(
            name="renamed",
            config=config.model_copy(update={"key_prefix": "x/"}),
        ),
    )
    assert edited.name == "renamed"

    # Editing or toggling the source works without agent:execute too.
    await configurer.update_event_source(
        source.id, EventSourceUpdate(config=_sns(f"{TOPIC}-2", bucket="my-bucket"))
    )
    await configurer.update_event_source(
        source.id, EventSourceUpdate(config=_sns(f"{TOPIC}-2"))
    )
    await configurer.update_event_source(
        source.id, EventSourceUpdate(status=TriggerStatus.OFFLINE)
    )
    reopened = await configurer.update_event_source(
        source.id, EventSourceUpdate(status=TriggerStatus.ONLINE)
    )
    assert reopened.status == TriggerStatus.ONLINE

    # Connecting an agent or turning an agent binding online is still refused.
    third_preset = AgentPreset(
        workspace_id=svc_role.workspace_id,
        name="Third",
        slug=f"third-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add(third_preset)
    await session.commit()
    with pytest.raises(ScopeDeniedError):
        await configurer.create_binding(
            trigger.id,
            TriggerBindingCreate(
                target=AgentBindingTarget(
                    type=TriggerTargetType.AGENT,
                    agent_preset_id=third_preset.id,
                    instruction="i",
                )
            ),
        )
    with pytest.raises(ScopeDeniedError):
        await configurer.update_binding(
            trigger.id,
            offline_binding.id,
            TriggerBindingUpdate(status=TriggerStatus.ONLINE),
        )
    with pytest.raises(ScopeDeniedError):
        await configurer.update_binding(
            trigger.id,
            offline_binding.id,
            TriggerBindingUpdate(instruction="changed"),
        )

    # Switching the trigger off stays open to trigger:update alone.
    off = await configurer.update_trigger(
        trigger.id, TriggerUpdate(status=TriggerStatus.OFFLINE)
    )
    assert off.status == TriggerStatus.OFFLINE


def test_long_topic_names_are_accepted() -> None:
    # AWS allows topic names up to 256 characters.
    prefix = "arn:aws-us-gov:sns:us-gov-west-1:123456789012:"
    assert AwsSnsSourceConfig(
        kind=EventSourceKind.AWS_SNS, topic_arn=prefix + "a" * 256
    )
    with pytest.raises(ValueError):
        AwsSnsSourceConfig(kind=EventSourceKind.AWS_SNS, topic_arn=prefix + "a" * 257)


# ----- Helpers -----


def test_occurrence_key_is_stable_and_distinguishes_versions() -> None:
    key = build_occurrence_key(bucket="b", key="k", version_id="v1", sequencer="s")

    assert len(key) == 64
    assert key == build_occurrence_key(
        bucket="b", key="k", version_id="v1", sequencer="s"
    )
    assert key != build_occurrence_key(
        bucket="b", key="k", version_id="v2", sequencer="s"
    )
    # Field boundaries are kept: ("ab", "c") is not ("a", "bc").
    assert build_occurrence_key(
        bucket="ab", key="c", version_id=None, sequencer=None
    ) != build_occurrence_key(bucket="a", key="bc", version_id=None, sequencer=None)


async def test_gated_writes_take_the_workspace_config_lock(
    service: TriggersService,
    workflow: Workflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trigger config writes serialize on one workspace lock."""
    trigger_id = await _trigger(service)
    source_id = _os((await service.get_trigger(trigger_id)).config).source_id
    keys: list[int] = []
    # TriggersService._lock_config takes it through the shared helper.
    real_lock = db_locks.pg_advisory_xact_lock

    async def recording_lock(session: AsyncSession, key: int) -> None:
        keys.append(key)
        await real_lock(session, key)

    monkeypatch.setattr(db_locks, "pg_advisory_xact_lock", recording_lock)

    binding = await service.create_binding(
        trigger_id,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(workflow.id),
            )
        ),
    )
    await service.update_binding(
        trigger_id, binding.id, TriggerBindingUpdate(status=TriggerStatus.ONLINE)
    )
    await service.update_trigger(trigger_id, TriggerUpdate(status=TriggerStatus.ONLINE))
    await service.update_event_source(
        source_id, EventSourceUpdate(status=TriggerStatus.ONLINE)
    )
    await service.delete_binding(trigger_id, binding.id)

    assert len(keys) == 5
    assert len(set(keys)) == 1


# ----- Binding health -----


def _valid_dsl_content() -> dict[str, object]:
    return DSLInput.model_validate(
        {
            "title": "Published",
            "description": "",
            "entrypoint": {"ref": "start"},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        }
    ).model_dump(exclude_unset=True)


async def test_binding_health_reports_each_cause(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
) -> None:
    """Every cause of a dropped target surfaces as cannot_start with a plain reason."""
    trigger_id = await _trigger(service)

    published = Workflow(
        workspace_id=svc_workspace.id, title="Published", description="", version=1
    )
    unpublished = Workflow(
        workspace_id=svc_workspace.id, title="Draft", description="", version=None
    )
    missing_def = Workflow(
        workspace_id=svc_workspace.id, title="Missing def", description="", version=1
    )
    invalid_def = Workflow(
        workspace_id=svc_workspace.id, title="Invalid def", description="", version=1
    )
    live_preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Live preset",
        slug=f"live-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    deleted_preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Deleted preset",
        slug=f"deleted-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add_all(
        [
            published,
            unpublished,
            missing_def,
            invalid_def,
            live_preset,
            deleted_preset,
        ]
    )
    await session.flush()
    session.add_all(
        [
            WorkflowDefinition(
                workspace_id=svc_workspace.id,
                workflow_id=published.id,
                version=1,
                content=_valid_dsl_content(),
            ),
            WorkflowDefinition(
                workspace_id=svc_workspace.id,
                workflow_id=invalid_def.id,
                version=1,
                content={"broken": True},
            ),
        ]
    )
    await session.commit()

    for wf in (published, unpublished, missing_def, invalid_def):
        await service.create_binding(
            trigger_id,
            TriggerBindingCreate(
                target=WorkflowBindingTarget(
                    type=TriggerTargetType.WORKFLOW,
                    workflow_id=WorkflowUUID.new(wf.id),
                )
            ),
        )
    for preset_row in (live_preset, deleted_preset):
        await service.create_binding(
            trigger_id,
            TriggerBindingCreate(
                target=AgentBindingTarget(
                    type=TriggerTargetType.AGENT,
                    agent_preset_id=preset_row.id,
                    instruction="Triage the event.",
                )
            ),
        )

    # Soft-delete one preset after binding it.
    await session.execute(
        sql_update(AgentPreset)
        .where(AgentPreset.id == deleted_preset.id)
        .values(deleted_at=datetime.now(UTC))
    )
    await session.commit()

    trigger = await service.get_trigger(trigger_id)
    by_name = {b.target_name: b for b in trigger.bindings}

    assert by_name["Published"].health is TriggerBindingHealth.OK
    assert by_name["Published"].health_reason is None

    assert by_name["Live preset"].health is TriggerBindingHealth.OK
    assert by_name["Live preset"].health_reason is None

    assert by_name["Draft"].health is TriggerBindingHealth.CANNOT_START
    assert by_name["Draft"].health_reason is not None
    assert "not been published" in by_name["Draft"].health_reason

    assert by_name["Missing def"].health is TriggerBindingHealth.CANNOT_START
    assert by_name["Missing def"].health_reason is not None
    assert "no published definition" in by_name["Missing def"].health_reason

    assert by_name["Invalid def"].health is TriggerBindingHealth.CANNOT_START
    assert by_name["Invalid def"].health_reason is not None
    assert "invalid" in by_name["Invalid def"].health_reason

    assert by_name["Deleted preset"].health is TriggerBindingHealth.CANNOT_START
    assert by_name["Deleted preset"].health_reason == "The agent preset was deleted."

    # Deleted workflow case: the classifier reports cannot_start when a workflow
    # row is missing (e.g. if a binding ever outlives its workflow).
    deleted_health, deleted_reason = triggers_service._binding_health(
        TriggerTargetType.WORKFLOW,
        workflow_exists=False,
        workflow_version=None,
        publish_state=None,
        preset_exists=False,
        preset_deleted_at=None,
    )
    assert deleted_health is TriggerBindingHealth.CANNOT_START
    assert deleted_reason == "The workflow was deleted."


async def test_create_and_update_binding_warn_on_unpublished_workflow(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
) -> None:
    """Binding an unpublished workflow succeeds and returns a cannot_start warning."""
    trigger_id = await _trigger(service)
    draft = Workflow(
        workspace_id=svc_workspace.id, title="Draft", description="", version=None
    )
    session.add(draft)
    await session.commit()

    binding = await service.create_binding(
        trigger_id,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(draft.id),
            ),
            status=TriggerStatus.OFFLINE,
        ),
    )
    created = await service.read_binding(binding)
    assert created.health is TriggerBindingHealth.CANNOT_START
    assert created.health_reason is not None
    assert "not been published" in created.health_reason

    updated_row = await service.update_binding(
        trigger_id, binding.id, TriggerBindingUpdate(status=TriggerStatus.ONLINE)
    )
    updated = await service.read_binding(updated_row)
    assert updated.health is TriggerBindingHealth.CANNOT_START
    assert updated.health_reason is not None

    # Publishing the workflow clears the warning on the very next read.
    draft.version = 1
    session.add(
        WorkflowDefinition(
            workspace_id=svc_workspace.id,
            workflow_id=draft.id,
            version=1,
            content=_valid_dsl_content(),
        )
    )
    await session.commit()

    healed = await service.read_binding(updated_row)
    assert healed.health is TriggerBindingHealth.OK
    assert healed.health_reason is None


async def test_list_triggers_computes_binding_health_in_one_batched_query(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
) -> None:
    """Listing multiple triggers with many bindings never issues per-row health queries."""
    workflows: list[Workflow] = []
    for index in range(4):
        published = index % 2 == 0
        wf = Workflow(
            workspace_id=svc_workspace.id,
            title=f"Workflow {index}",
            description="",
            version=1 if published else None,
        )
        session.add(wf)
        workflows.append(wf)
    await session.flush()
    for index, wf in enumerate(workflows):
        if index % 2 == 0:
            session.add(
                WorkflowDefinition(
                    workspace_id=svc_workspace.id,
                    workflow_id=wf.id,
                    version=1,
                    content=_valid_dsl_content(),
                )
            )
    await session.commit()

    for index in range(4):
        trigger_id = await _trigger(service, prefix=f"p{index}/")
        for wf in workflows:
            await service.create_binding(
                trigger_id,
                TriggerBindingCreate(
                    target=WorkflowBindingTarget(
                        type=TriggerTargetType.WORKFLOW,
                        workflow_id=WorkflowUUID.new(wf.id),
                    )
                ),
            )

    statements: list[str] = []

    def _record_sql(_conn, _cursor, statement: str, *_args) -> None:
        statements.append(statement)

    sync_engine = session.get_bind()
    event.listen(sync_engine, "before_cursor_execute", _record_sql)
    try:
        page = await service.list_triggers(PageParams(limit=50))
    finally:
        event.remove(sync_engine, "before_cursor_execute", _record_sql)

    assert len(page.items) == 4
    assert sum(len(item.bindings) for item in page.items) == 16
    binding_queries = [s for s in statements if "FROM trigger_binding" in s]
    definition_queries = [s for s in statements if "FROM workflow_definition" in s]
    assert len(binding_queries) == 1
    assert len(definition_queries) == 1
    for item in page.items:
        health_by_name = {b.target_name: b.health for b in item.bindings}
        assert health_by_name == {
            "Workflow 0": TriggerBindingHealth.OK,
            "Workflow 1": TriggerBindingHealth.CANNOT_START,
            "Workflow 2": TriggerBindingHealth.OK,
            "Workflow 3": TriggerBindingHealth.CANNOT_START,
        }
