"""Managed SNS event sources: validation, provisioning, teardown, and reconciliation."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import orjson
import pytest
from botocore import UNSIGNED
from botocore.exceptions import ClientError
from pydantic import ValidationError
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.engine import get_async_engine
from tracecat.db.models import EventOutbox, EventSource, Organization, Workspace
from tracecat.db.rls import set_rls_context
from tracecat.db.soft_delete import with_deleted
from tracecat.db.tenant_rls import enable_workspace_table_rls
from tracecat.exceptions import TracecatManagementError, TracecatValidationError
from tracecat.organization import management as org_management
from tracecat.organization.management import delete_organization_with_cleanup
from tracecat.triggers.enums import (
    EventSourceKind,
    ProvisioningStatus,
    SubscriptionStatus,
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.ingest import service as ingest_service
from tracecat.triggers.ingest.aws_sns import confirm as sns_confirm
from tracecat.triggers.ingest.aws_sns.types import SnsTopic
from tracecat.triggers.ingest.types import IngestError, IngestErrorCode, IngestSource
from tracecat.triggers.managed_sns import client as managed_sns_client
from tracecat.triggers.managed_sns import reconciler as managed_sns_reconciler
from tracecat.triggers.managed_sns import service as managed_sns_service
from tracecat.triggers.managed_sns.client import (
    Aioboto3ManagedSnsClient,
    AwsCallerIdentity,
    ManagedSnsAction,
    ManagedSnsClientError,
    SnsSubscription,
)
from tracecat.triggers.managed_sns.policy import (
    MANAGED_SNS_DELIVERY_POLICY,
    build_managed_topic_policy,
    is_managed_topic_arn,
    managed_topic_name,
)
from tracecat.triggers.managed_sns.reconciler import (
    ReconcileBatchRequest,
    ReconcileBatchResult,
    reconcile_managed_sns_batch,
    wait_for_managed_sns_work,
)
from tracecat.triggers.managed_sns.service import ManagedSnsProvisioner
from tracecat.triggers.schemas import (
    AwsSnsManagedSourceConfig,
    AwsSnsManagedSourceConfigRead,
    AwsSnsSourceConfig,
    EventSourceCreate,
    EventSourceUpdate,
    ObjectStorageTriggerConfig,
    TriggerCreate,
)
from tracecat.triggers.service import TriggersService, read_event_source
from tracecat.triggers.types import event_source_endpoint_url
from tracecat.workspaces.service import WorkspaceService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

PLATFORM_ACCOUNT = "999988887777"
CUSTOMER_ACCOUNT = "123456789012"
OTHER_ACCOUNT = "210987654321"
PUBLIC_API_URL = "https://app.tracecat.example/api"
TOPIC_PREFIX = "tracecat-test-ingest-"

PENDING = ProvisioningStatus.PENDING.value
READY = ProvisioningStatus.READY.value
FAILED = ProvisioningStatus.FAILED.value
DELETING = ProvisioningStatus.DELETING.value


def _error(
    action: ManagedSnsAction, code: str, *, retryable: bool
) -> ManagedSnsClientError:
    return ManagedSnsClientError(action=action, code=code, retryable=retryable)


@dataclass
class _Topic:
    tags: tuple[tuple[str, str], ...]
    policy: str | None = None
    subscriptions: list[SnsSubscription] = field(default_factory=list)


class FakeManagedSnsClient:
    """In-memory SNS (+ STS identity) with fault injection and call hooks."""

    def __init__(self) -> None:
        self.topics: dict[str, _Topic] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_next: dict[str, ManagedSnsClientError] = {}
        self.auto_confirm = False
        self.on_create_topic: Callable[[str], Awaitable[None]] | None = None
        self.on_list: Callable[[], Awaitable[None]] | None = None
        self.on_delete_topic: Callable[[], Awaitable[None]] | None = None

    def _call(self, action: str, **kwargs: Any) -> None:
        self.calls.append((action, kwargs))
        if exc := self.fail_next.pop(action, None):
            raise exc

    def count(self, action: str) -> int:
        return sum(1 for name, _ in self.calls if name == action)

    async def create_topic(
        self, *, region: str, name: str, tags: Sequence[tuple[str, str]]
    ) -> str:
        self._call("CreateTopic", region=region, name=name)
        arn = f"arn:aws:sns:{region}:{PLATFORM_ACCOUNT}:{name}"
        self.topics.setdefault(arn, _Topic(tags=tuple(tags)))
        if self.on_create_topic is not None:
            await self.on_create_topic(arn)
        return arn

    async def set_topic_policy(
        self, *, region: str, topic_arn: str, policy: str
    ) -> None:
        self._call("SetTopicAttributes", topic_arn=topic_arn)
        if topic_arn not in self.topics:
            raise _error("SetTopicAttributes", "NotFound", retryable=False)
        self.topics[topic_arn].policy = policy

    async def list_subscriptions_by_topic(
        self, *, region: str, topic_arn: str
    ) -> list[SnsSubscription] | None:
        self._call("ListSubscriptionsByTopic", topic_arn=topic_arn)
        if self.on_list is not None:
            await self.on_list()
        topic = self.topics.get(topic_arn)
        return None if topic is None else list(topic.subscriptions)

    async def subscribe(
        self, *, region: str, topic_arn: str, endpoint: str, delivery_policy: str
    ) -> None:
        self._call("Subscribe", endpoint=endpoint, delivery_policy=delivery_policy)
        arn = (
            f"{topic_arn}:{uuid.uuid4()}"
            if self.auto_confirm
            else "PendingConfirmation"
        )
        self.topics[topic_arn].subscriptions.append(
            SnsSubscription(subscription_arn=arn, protocol="https", endpoint=endpoint)
        )

    async def unsubscribe(self, *, region: str, subscription_arn: str) -> None:
        self._call("Unsubscribe", subscription_arn=subscription_arn)
        for topic in self.topics.values():
            topic.subscriptions = [
                s for s in topic.subscriptions if s.subscription_arn != subscription_arn
            ]

    async def delete_topic(self, *, region: str, topic_arn: str) -> None:
        self._call("DeleteTopic", topic_arn=topic_arn)
        self.topics.pop(topic_arn, None)
        if self.on_delete_topic is not None:
            await self.on_delete_topic()

    async def get_caller_identity(self, *, fallback_region: str) -> AwsCallerIdentity:
        self._call("GetCallerIdentity", fallback_region=fallback_region)
        return AwsCallerIdentity(partition="aws", account_id=PLATFORM_ACCOUNT)


def _managed(
    *,
    bucket: str = "customer-logs",
    aws_account_id: str = CUSTOMER_ACCOUNT,
    region: str = "us-east-1",
) -> AwsSnsManagedSourceConfig:
    return AwsSnsManagedSourceConfig(
        kind=EventSourceKind.AWS_SNS_MANAGED,
        bucket=bucket,
        aws_account_id=aws_account_id,
        region=region,
    )


async def _row(session: AsyncSession, source_id: uuid.UUID) -> EventSource | None:
    """The source row as stored, including soft-deleted rows."""
    session.expire_all()
    return await session.scalar(
        with_deleted(select(EventSource).where(EventSource.id == source_id))
    )


async def _age(session: AsyncSession, source_id: uuid.UUID) -> None:
    """Move ``updated_at`` past the retry backoff."""
    await session.execute(
        update(EventSource)
        .where(EventSource.id == source_id)
        .values(updated_at=datetime.now(UTC) - timedelta(minutes=5))
    )
    await session.commit()


@pytest.fixture(autouse=True)
def entitled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _entitled(self: TriggersService, entitlement: object) -> bool:
        return True

    monkeypatch.setattr(TriggersService, "has_entitlement", _entitled)


@pytest.fixture(autouse=True)
def bind_bypass_rls_session(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Route the provisioner's bypass-RLS sessions through the test transaction."""

    @asynccontextmanager
    async def _session_cm() -> AsyncGenerator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        managed_sns_service, "get_async_session_bypass_rls_context_manager", _session_cm
    )


@pytest.fixture(autouse=True)
def managed_sns_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", True)
    monkeypatch.setattr(
        config, "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", ("us-east-1", "eu-west-1")
    )
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_TOPIC_PREFIX", TOPIC_PREFIX)
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", 25)
    monkeypatch.setattr(config, "TRACECAT__PUBLIC_API_URL", PUBLIC_API_URL)
    monkeypatch.setattr(managed_sns_service, "ORPHAN_DELETE_DELAY_SECONDS", 0)


@pytest.fixture
def service(session: AsyncSession, svc_role: Role) -> TriggersService:
    return TriggersService(session, svc_role)


@pytest.fixture
def fake() -> FakeManagedSnsClient:
    return FakeManagedSnsClient()


@pytest.fixture
def provisioner(fake: FakeManagedSnsClient) -> ManagedSnsProvisioner:
    return ManagedSnsProvisioner(fake)


@pytest.fixture
def new_source(service: TriggersService) -> Callable[..., Awaitable[EventSource]]:
    async def _create(
        bucket: str = "customer-logs", status: TriggerStatus = TriggerStatus.OFFLINE
    ) -> EventSource:
        return await service.create_event_source(
            EventSourceCreate(
                name=f"Managed {bucket}", config=_managed(bucket=bucket), status=status
            )
        )

    return _create


type NewSource = Callable[..., Awaitable[EventSource]]


# ----- Validation and API refusals -----


def test_managed_config_normalizes_input_and_ignores_topic_arn() -> None:
    cfg = AwsSnsManagedSourceConfig.model_validate(
        {
            "kind": "aws_sns_managed",
            "bucket": "arn:aws:s3:::customer-logs",
            "aws_account_id": f" {CUSTOMER_ACCOUNT} ",
            "region": " US-EAST-1 ",
            # Read-only output must never be accepted as input.
            "topic_arn": "arn:aws:sns:us-east-1:111111111111:attacker-topic",
        }
    )
    assert (cfg.bucket, cfg.aws_account_id, cfg.region) == (
        "customer-logs",
        CUSTOMER_ACCOUNT,
        "us-east-1",
    )
    assert not hasattr(cfg, "topic_arn")

    with pytest.raises(ValidationError, match="another AWS partition"):
        AwsSnsManagedSourceConfig.model_validate(
            {
                "kind": "aws_sns_managed",
                "bucket": "arn:aws-cn:s3:::customer-logs",
                "aws_account_id": CUSTOMER_ACCOUNT,
                "region": "us-east-1",
            }
        )
    gov = AwsSnsManagedSourceConfig.model_validate(
        {
            "kind": "aws_sns_managed",
            "bucket": "arn:aws-us-gov:s3:::customer-logs",
            "aws_account_id": CUSTOMER_ACCOUNT,
            "region": "us-gov-west-1",
        }
    )
    assert gov.bucket == "customer-logs"


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("bucket", ""),
        ("bucket", "   "),
        ("bucket", "UPPERCASE-INVALID"),
        ("aws_account_id", "12345"),
        ("aws_account_id", "12345678901a"),
        ("aws_account_id", "١٢٣٤٥٦٧٨٩٠١٢"),
        ("region", "not-a-region"),
        ("region", "us-east-1;drop"),
        ("region", "us-east-١"),
    ],
)
def test_managed_config_rejects_invalid_fields(field_name: str, value: str) -> None:
    payload = {
        "kind": "aws_sns_managed",
        "bucket": "customer-logs",
        "aws_account_id": CUSTOMER_ACCOUNT,
        "region": "us-east-1",
        field_name: value,
    }
    with pytest.raises(ValidationError):
        AwsSnsManagedSourceConfig.model_validate(payload)


async def test_create_refused_when_feature_disabled_but_byo_unaffected(
    service: TriggersService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", False)
    with pytest.raises(TriggerError, match="not enabled") as exc_info:
        await service.create_event_source(
            EventSourceCreate(name="Managed", config=_managed())
        )
    assert exc_info.value.code is TriggerErrorCode.INVALID

    byo = await service.create_event_source(
        EventSourceCreate(
            name="BYO",
            config=AwsSnsSourceConfig(
                kind=EventSourceKind.AWS_SNS,
                topic_arn=f"arn:aws:sns:us-east-1:{CUSTOMER_ACCOUNT}:byo-topic",
            ),
        )
    )
    assert byo.provisioning_status == READY
    assert read_event_source(byo, service.role).endpoint_url is not None


async def test_create_refused_when_region_not_allowed(
    service: TriggersService, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(TriggerError) as exc_info:
        await service.create_event_source(
            EventSourceCreate(
                name="Other region", config=_managed(region="ap-southeast-1")
            )
        )
    assert exc_info.value.code is TriggerErrorCode.INVALID
    assert "ap-southeast-1" in str(exc_info.value)
    assert "us-east-1" in str(exc_info.value)

    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", ())
    with pytest.raises(TriggerError, match="No regions are enabled"):
        await service.create_event_source(
            EventSourceCreate(name="No regions", config=_managed())
        )


async def test_create_refused_at_workspace_cap_including_deleting_rows(
    service: TriggersService,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", 2)
    first = await new_source("bucket-one")
    await new_source("bucket-two")
    with pytest.raises(TriggerError, match="limit of 2") as exc_info:
        await new_source("bucket-three")
    assert exc_info.value.code is TriggerErrorCode.CONFLICT

    # A deleting row still counts until its topic is torn down.
    await service.delete_event_source(first.id)
    with pytest.raises(TriggerError, match="limit of 2"):
        await new_source("bucket-three")

    await provisioner.teardown_source(first.id)
    assert (await new_source("bucket-three")).provisioning_status == PENDING


async def test_two_concurrent_sessions_at_workspace_cap_allow_only_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two real sessions racing at cap=1 create exactly one managed source."""
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", 1)
    engine = get_async_engine()
    org = Organization(
        id=uuid.uuid4(),
        name=f"CapRace-{uuid.uuid4().hex[:8]}",
        slug=f"cap-{uuid.uuid4().hex[:8]}",
    )
    ws = Workspace(id=uuid.uuid4(), name="cap-ws", organization_id=org.id)
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        setup.add_all([org, ws])
        await setup.commit()

    role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=org.id,
        workspace_id=ws.id,
        scopes=ADMIN_SCOPES,
    )
    both_ready = asyncio.Barrier(2)

    async def _create(idx: int) -> str:
        async with AsyncSession(engine, expire_on_commit=False) as sess:
            await both_ready.wait()
            try:
                await TriggersService(sess, role).create_event_source(
                    EventSourceCreate(
                        name=f"Race-{idx}", config=_managed(bucket=f"race-b-{idx}")
                    )
                )
            except TriggerError as exc:
                assert exc.code is TriggerErrorCode.CONFLICT
                return "conflict"
            return "created"

    try:
        assert sorted(await asyncio.gather(_create(1), _create(2))) == [
            "conflict",
            "created",
        ]
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(
                delete(EventSource).where(EventSource.workspace_id == ws.id)
            )
            await cleanup.execute(delete(Workspace).where(Workspace.id == ws.id))
            await cleanup.execute(delete(Organization).where(Organization.id == org.id))
            await cleanup.commit()


async def test_managed_read_hides_endpoint_url_and_exposes_read_only_topic_arn(
    service: TriggersService, new_source: NewSource
) -> None:
    source = await new_source()
    assert source.provisioning_status == PENDING
    read = read_event_source(source, service.role)
    assert read.endpoint_url is None
    assert isinstance(read.config, AwsSnsManagedSourceConfigRead)
    assert read.config.topic_arn is None

    # Object storage triggers can bind while provisioning is pending.
    trigger = await service.create_trigger(
        TriggerCreate(
            name="On upload",
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE, source_id=source.id, key_prefix="logs/"
            ),
        )
    )
    assert trigger.kind == TriggerKind.OBJECT_STORAGE.value


async def test_edit_keeps_topic_and_subscription_and_forbids_region_change(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    fake.auto_confirm = True
    source = await new_source()
    await provisioner.provision_source(source.id)
    # The periodic pass syncs the confirmed subscription.
    await provisioner.reconcile_ready_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    topic_arn = row.config["topic_arn"]
    assert row.subscription_status == SubscriptionStatus.CONFIRMED.value

    with pytest.raises(TriggerError) as region_exc:
        await service.update_event_source(
            source.id, EventSourceUpdate(config=_managed(region="eu-west-1"))
        )
    assert region_exc.value.code is TriggerErrorCode.INVALID

    updated = await service.update_event_source(
        source.id,
        EventSourceUpdate(
            config=_managed(bucket="new-bucket", aws_account_id=OTHER_ACCOUNT)
        ),
    )
    assert updated.config["topic_arn"] == topic_arn
    assert updated.provisioning_status == PENDING
    assert updated.subscription_status == SubscriptionStatus.CONFIRMED.value

    # Re-provisioning rewrites the policy on the same topic.
    await provisioner.provision_source(source.id)
    assert list(fake.topics) == [topic_arn]
    assert orjson.loads(
        fake.topics[topic_arn].policy or "{}"
    ) == build_managed_topic_policy(
        topic_arn=topic_arn,
        bucket="new-bucket",
        aws_account_id=OTHER_ACCOUNT,
        partition="aws",
    )

    # The topic was deleted out of band before an edit: re-provisioning
    # recreates it, and the row waits for the new subscription's confirmation,
    # even if the first attempt is interrupted right after CreateTopic.
    fake.auto_confirm = False
    await _set_subscription(session, source.id, "arn:aws:sns:old-subscription")
    fake.topics.clear()
    await service.update_event_source(
        source.id, EventSourceUpdate(config=_managed(bucket="third-bucket"))
    )

    async def _interrupt(_arn: str) -> None:
        fake.on_create_topic = None
        raise _error("CreateTopic", "InternalError", retryable=True)

    fake.on_create_topic = _interrupt
    await provisioner.provision_source(source.id)
    await provisioner.provision_source(source.id)
    assert list(fake.topics) == [topic_arn]
    row = await _row(session, source.id)
    assert row is not None
    assert (row.provisioning_status, row.subscription_status, row.subscription_ref) == (
        READY,
        SubscriptionStatus.PENDING.value,
        None,
    )


# ----- Provisioning -----


async def test_provision_happy_path_topic_policy_tags_and_subscription(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source()
    await provisioner.provision_source(source.id)

    row = await _row(session, source.id)
    assert row is not None
    topic_arn = (
        f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{TOPIC_PREFIX}{source.id.hex}"
    )
    assert row.provisioning_status == READY
    assert row.provisioning_error is None
    assert row.config["topic_arn"] == topic_arn
    # Subscribe's ARN is not proof of confirmation: the row stays pending.
    assert row.subscription_status == SubscriptionStatus.PENDING.value
    assert row.subscription_ref is None

    topic = fake.topics[topic_arn]
    assert topic.tags == (
        ("tracecat:managed", "true"),
        ("tracecat:source_id", str(source.id)),
        ("tracecat:workspace_id", str(source.workspace_id)),
    )
    assert orjson.loads(topic.policy or "{}") == {
        "Version": "2012-10-17",
        "Id": "tracecat-managed-sns-policy",
        "Statement": [
            {
                "Sid": "AllowConfiguredS3BucketPublish",
                "Effect": "Allow",
                "Principal": {"Service": "s3.amazonaws.com"},
                "Action": "sns:Publish",
                "Resource": topic_arn,
                "Condition": {
                    "ArnEquals": {"aws:SourceArn": "arn:aws:s3:::customer-logs"},
                    "StringEquals": {"aws:SourceAccount": CUSTOMER_ACCOUNT},
                },
            }
        ],
    }
    endpoint = event_source_endpoint_url(
        EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
    )
    assert [(s.protocol, s.endpoint) for s in topic.subscriptions] == [
        ("https", endpoint)
    ]
    subscribe_kwargs = [kw for name, kw in fake.calls if name == "Subscribe"]
    assert [kw["delivery_policy"] for kw in subscribe_kwargs] == [
        MANAGED_SNS_DELIVERY_POLICY
    ]

    # A retry while the subscription is still pending sends no second Subscribe.
    await provisioner.provision_source(source.id)
    assert fake.count("Subscribe") == 1


@pytest.mark.parametrize(
    "fail_action",
    ["CreateTopic", "SetTopicAttributes", "ListSubscriptionsByTopic", "Subscribe"],
)
async def test_crash_and_retry_at_each_step_never_creates_two_topics(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    fail_action: ManagedSnsAction,
) -> None:
    source = await new_source()
    fake.fail_next[fail_action] = _error(
        fail_action, "ServiceUnavailable", retryable=True
    )

    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == PENDING
    assert "Temporary AWS SNS error" in (row.provisioning_error or "")

    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == READY
    assert row.provisioning_error is None
    assert len(fake.topics) == 1


async def test_crash_after_create_topic_before_saving_arn_reuses_the_topic(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source()
    # CreateTopic succeeded in AWS, then the worker died before saving the ARN.
    precreated = await fake.create_topic(
        region="us-east-1", name=managed_topic_name(source.id), tags=()
    )

    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.config["topic_arn"] == precreated
    assert list(fake.topics) == [precreated]


async def test_permanent_error_marks_failed_and_periodic_pass_retries(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source()
    fake.fail_next["CreateTopic"] = _error(
        "CreateTopic", "OptInRequired", retryable=False
    )

    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == FAILED
    assert "us-east-1" in (row.provisioning_error or "")
    assert "not enabled" in (row.provisioning_error or "")

    await _age(session, source.id)
    assert await provisioner.reconcile_converge_batch() is None
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == READY


async def test_edit_during_create_topic_does_not_mark_stale_config_ready(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source("bucket-a")

    async def _edit(_arn: str) -> None:
        await service.update_event_source(
            source.id, EventSourceUpdate(config=_managed(bucket="bucket-b"))
        )

    fake.on_create_topic = _edit
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == PENDING
    assert row.config["bucket"] == "bucket-b"

    fake.on_create_topic = None
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == READY
    topic_arn = row.config["topic_arn"]
    assert orjson.loads(fake.topics[topic_arn].policy or "{}")["Statement"][0][
        "Condition"
    ]["ArnEquals"] == {"aws:SourceArn": "arn:aws:s3:::bucket-b"}


@pytest.mark.parametrize("stale_attempt_fails", [False, True])
async def test_stale_attempt_policy_landing_after_a_newer_ready_is_reapplied(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    stale_attempt_fails: bool,
) -> None:
    """A stale attempt for bucket A can write its policy after a newer attempt
    already made the row ready for bucket B. Whether the stale attempt then
    succeeds or fails, it sends the row back to ``pending`` and the policy is
    rewritten."""
    source = await new_source("bucket-a")

    async def _edit_and_newer_attempt_finishes(_arn: str) -> None:
        fake.on_create_topic = None
        await service.update_event_source(
            source.id, EventSourceUpdate(config=_managed(bucket="bucket-b"))
        )
        await ManagedSnsProvisioner(fake).provision_source(source.id)
        newer = await _row(session, source.id)
        assert newer is not None
        assert newer.provisioning_status == READY
        if stale_attempt_fails:
            fake.fail_next["ListSubscriptionsByTopic"] = _error(
                "ListSubscriptionsByTopic", "ServiceUnavailable", retryable=True
            )

    fake.on_create_topic = _edit_and_newer_attempt_finishes
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == PENDING

    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == READY
    assert orjson.loads(fake.topics[row.config["topic_arn"]].policy or "{}")[
        "Statement"
    ][0]["Condition"]["ArnEquals"] == {"aws:SourceArn": "arn:aws:s3:::bucket-b"}


async def test_stale_attempt_keeps_a_newer_permanent_failure(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    """Only a ``ready`` row is sent back to ``pending``: a newer attempt's
    permanent failure stays visible and keeps its retry backoff."""
    source = await new_source("bucket-a")

    async def _edit_and_newer_attempt_fails(_arn: str) -> None:
        fake.on_create_topic = None
        await service.update_event_source(
            source.id, EventSourceUpdate(config=_managed(bucket="bucket-b"))
        )
        fake.fail_next["CreateTopic"] = _error(
            "CreateTopic", "OptInRequired", retryable=False
        )
        await ManagedSnsProvisioner(fake).provision_source(source.id)

    fake.on_create_topic = _edit_and_newer_attempt_fails
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == FAILED
    assert "not enabled" in (row.provisioning_error or "")


async def test_delete_during_create_topic_saves_arn_for_teardown(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source()

    async def _delete(_arn: str) -> None:
        await service.delete_event_source(source.id)

    fake.on_create_topic = _delete
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == DELETING
    assert row.config["topic_arn"] in fake.topics

    await provisioner.teardown_source(source.id)
    assert fake.topics == {}
    assert await _row(session, source.id) is None


async def test_create_after_row_removed_deletes_the_topic_with_retry(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    """A stale attempt whose row was torn down meanwhile deletes its own topic."""
    source = await new_source()

    async def _hard_delete(_arn: str) -> None:
        await session.execute(delete(EventSource).where(EventSource.id == source.id))
        await session.commit()
        fake.fail_next["DeleteTopic"] = _error(
            "DeleteTopic", "ServiceUnavailable", retryable=True
        )

    fake.on_create_topic = _hard_delete
    await provisioner.provision_source(source.id)
    assert fake.topics == {}
    assert [name for name, _ in fake.calls] == [
        "CreateTopic",
        "DeleteTopic",
        "DeleteTopic",
    ]


# ----- Teardown -----


async def test_teardown_keeps_row_until_topic_is_deleted(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    fake.auto_confirm = True
    source = await new_source()
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    topic_arn = row.config["topic_arn"]
    pending = SnsSubscription(
        subscription_arn="PendingConfirmation",
        protocol="https",
        endpoint="https://other",
    )
    fake.topics[topic_arn].subscriptions.append(pending)
    session.add(
        EventOutbox(
            workspace_id=source.workspace_id,
            kind=TriggerKind.OBJECT_STORAGE.value,
            source_id=source.id,
            occurrence_key="occ-1",
            payload={"key": "a.json"},
        )
    )
    await session.commit()

    await service.delete_event_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.deleted_at is not None
    assert row.provisioning_status == DELETING
    assert (
        await session.scalar(
            select(EventOutbox).where(EventOutbox.source_id == source.id)
        )
        is None
    )

    fake.fail_next["DeleteTopic"] = _error(
        "DeleteTopic", "InternalError", retryable=True
    )
    await provisioner.teardown_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_error is not None

    await provisioner.teardown_source(source.id)
    assert fake.topics == {}
    # Only the confirmed subscription is unsubscribed; pending ones have no ARN.
    assert fake.count("Unsubscribe") == 1
    assert await _row(session, source.id) is None


async def test_teardown_after_crash_before_saving_arn_rebuilds_it_from_sts(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source()
    await fake.create_topic(
        region="us-east-1", name=managed_topic_name(source.id), tags=()
    )
    await service.delete_event_source(source.id)

    fake.fail_next["GetCallerIdentity"] = _error(
        "GetCallerIdentity", "ServiceUnavailable", retryable=True
    )
    await provisioner.teardown_source(source.id)
    assert len(fake.topics) == 1
    assert await _row(session, source.id) is not None

    await provisioner.teardown_source(source.id)
    assert fake.topics == {}
    assert ("GetCallerIdentity", {"fallback_region": "us-east-1"}) in fake.calls
    assert await _row(session, source.id) is None


@pytest.mark.parametrize("topic_saved", [False, True])
async def test_teardown_keeps_row_when_stale_attempt_saves_topic_arn_meanwhile(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    topic_saved: bool,
) -> None:
    """The final DELETE only runs if nothing wrote the row since teardown
    loaded it, so a topic saved meanwhile is never orphaned. With
    ``topic_saved`` the stale attempt recreates the same ARN."""
    source = await new_source()
    if topic_saved:
        await provisioner.provision_source(source.id)
    await service.delete_event_source(source.id)
    stale = ManagedSnsProvisioner(fake)

    async def _stale_create_lands() -> None:
        # A stale provisioning attempt creates the topic and saves its ARN on
        # the deleting row after teardown deleted it, before the row DELETE.
        fake.on_delete_topic = None
        assert await stale._create_topic(source, "us-east-1") is None

    fake.on_delete_topic = _stale_create_lands
    await provisioner.teardown_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == DELETING
    assert row.config["topic_arn"] in fake.topics

    await provisioner.teardown_source(source.id)
    assert fake.topics == {}
    assert await _row(session, source.id) is None


@pytest.mark.parametrize(
    ("action", "code"),
    [
        ("GetCallerIdentity", "RegionDisabledException"),
        ("ListSubscriptionsByTopic", "OptInRequired"),
        ("ListSubscriptionsByTopic", "AccessDenied"),
        ("DeleteTopic", "Throttling"),
    ],
)
async def test_teardown_keeps_row_on_every_error(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    action: ManagedSnsAction,
    code: str,
) -> None:
    source = await new_source()
    if action != "GetCallerIdentity":  # Otherwise teardown must rebuild the ARN.
        await provisioner.provision_source(source.id)
    await service.delete_event_source(source.id)
    fake.fail_next[action] = _error(action, code, retryable=code == "Throttling")

    await provisioner.teardown_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == DELETING
    assert row.provisioning_error is not None


async def test_teardown_and_repair_never_touch_topics_outside_the_prefix(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    foreign_arn = f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:other-team-topic"
    source = await new_source()
    source.provisioning_status = READY
    source.config = {**source.config, "topic_arn": foreign_arn}
    await session.commit()
    fake.topics[foreign_arn] = _Topic(tags=())

    await provisioner.reconcile_ready_source(source.id)
    await service.delete_event_source(source.id)
    await provisioner.teardown_source(source.id)

    assert fake.calls == []
    assert foreign_arn in fake.topics
    assert await _row(session, source.id) is not None

    source_id = uuid.uuid4()
    name = managed_topic_name(source_id)
    assert is_managed_topic_arn(
        f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{name}",
        source_id=source_id,
        region="us-east-1",
    )
    for wrong in (
        f"arn:aws:sns:eu-west-1:{PLATFORM_ACCOUNT}:{name}",
        f"arn:aws-cn:sns:us-east-1:{PLATFORM_ACCOUNT}:{name}",
        f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{managed_topic_name(uuid.uuid4())}",
    ):
        assert not is_managed_topic_arn(wrong, source_id=source_id, region="us-east-1")


# ----- Periodic repair of ready sources -----


async def test_repair_rewrites_a_stale_topic_policy(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    """A stale attempt can leave an old policy on a ``ready`` topic; the next
    repair pass writes the policy for the current config again."""
    source = await new_source()
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    topic_arn = row.config["topic_arn"]
    fake.topics[topic_arn].policy = orjson.dumps(
        build_managed_topic_policy(
            topic_arn=topic_arn,
            bucket="old-bucket",
            aws_account_id=OTHER_ACCOUNT,
            partition="aws",
        )
    ).decode()

    await provisioner.reconcile_ready_source(source.id)
    assert orjson.loads(
        fake.topics[topic_arn].policy or "{}"
    ) == build_managed_topic_policy(
        topic_arn=topic_arn,
        bucket="customer-logs",
        aws_account_id=CUSTOMER_ACCOUNT,
        partition="aws",
    )


async def test_repair_resubscribes_and_recreates_a_deleted_topic(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source()
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    topic_arn = row.config["topic_arn"]
    endpoint = event_source_endpoint_url(
        EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
    )

    # SNS confirmed out of band: the row is synced to confirmed.
    confirmed_arn = f"{topic_arn}:sub-1"
    fake.topics[topic_arn].subscriptions = [
        SnsSubscription(
            subscription_arn=confirmed_arn, protocol="https", endpoint=endpoint
        )
    ]
    await provisioner.reconcile_ready_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert (row.subscription_status, row.subscription_ref) == (
        SubscriptionStatus.CONFIRMED.value,
        confirmed_arn,
    )

    # The subscription was removed: back to pending and subscribed again.
    fake.topics[topic_arn].subscriptions.clear()
    await provisioner.reconcile_ready_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert (row.subscription_status, row.subscription_ref) == (
        SubscriptionStatus.PENDING.value,
        None,
    )
    assert len(fake.topics[topic_arn].subscriptions) == 1

    # The topic was deleted while confirmed: the same topic is recreated with
    # policy and subscription, and the row waits for the new confirmation.
    await _set_subscription(session, source.id, confirmed_arn)
    fake.topics.clear()
    await provisioner.reconcile_ready_source(source.id)
    assert fake.topics[topic_arn].policy is not None
    assert len(fake.topics[topic_arn].subscriptions) == 1
    row = await _row(session, source.id)
    assert row is not None
    assert (row.subscription_status, row.subscription_ref) == (
        SubscriptionStatus.PENDING.value,
        None,
    )


async def _set_subscription(
    session: AsyncSession, source_id: uuid.UUID, ref: str
) -> None:
    await session.execute(
        update(EventSource)
        .where(EventSource.id == source_id)
        .values(
            subscription_status=SubscriptionStatus.CONFIRMED.value, subscription_ref=ref
        )
    )
    await session.commit()


@pytest.mark.parametrize("listed_confirmed", [False, True])
async def test_repair_does_not_overwrite_a_confirmation_that_lands_meanwhile(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    listed_confirmed: bool,
) -> None:
    """Both repair writes (mark pending, sync a listed confirmation) are
    compare-and-set against the row the worker loaded."""
    source = await new_source()
    await provisioner.provision_source(source.id)
    await _set_subscription(session, source.id, "arn:aws:sns:old-subscription")
    row = await _row(session, source.id)
    assert row is not None
    listed = fake.topics[row.config["topic_arn"]].subscriptions
    listed.clear()
    if listed_confirmed:
        endpoint = event_source_endpoint_url(
            EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
        )
        listed.append(
            SnsSubscription(
                subscription_arn="arn:aws:sns:stale-listing",
                protocol="https",
                endpoint=endpoint,
            )
        )

    async def _confirm() -> None:
        # The API's ConfirmSubscription handler lands after the worker loaded
        # the row but before it marks the subscription pending. The worker's
        # loaded row must stay stale, so the write skips the identity map.
        await session.execute(
            update(EventSource)
            .where(EventSource.id == source.id)
            .values(
                subscription_status=SubscriptionStatus.CONFIRMED.value,
                subscription_ref="arn:aws:sns:fast-confirmed",
            )
            .execution_options(synchronize_session=False)
        )

    fake.on_list = _confirm
    await provisioner.reconcile_ready_source(source.id)
    row = await _row(session, source.id)
    assert row is not None
    assert row.subscription_status == SubscriptionStatus.CONFIRMED.value
    assert row.subscription_ref == "arn:aws:sns:fast-confirmed"


async def test_converge_pages_through_every_ready_source(
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(managed_sns_service, "CONVERGE_BATCH_SIZE", 2)
    for idx in range(3):
        await provisioner.provision_source((await new_source(f"bucket-{idx}")).id)
    for topic in fake.topics.values():
        topic.subscriptions.clear()

    cursor = await provisioner.reconcile_converge_batch()
    assert cursor is not None
    assert await provisioner.reconcile_converge_batch(ready_after_id=cursor) is None
    assert all(len(topic.subscriptions) == 1 for topic in fake.topics.values())


async def test_converge_page_out_of_time_resumes_after_the_last_finished_source(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow page returns its cursor before the activity times out, and always
    repairs at least one ready source, even after failed retries used the time."""
    monkeypatch.setattr(managed_sns_service, "CONVERGE_PAGE_SECONDS", 0)
    failed = await new_source("bucket-failed")
    fake.fail_next["CreateTopic"] = _error(
        "CreateTopic", "OptInRequired", retryable=False
    )
    await provisioner.provision_source(failed.id)
    await _age(session, failed.id)
    ids = []
    for idx in range(2):
        source = await new_source(f"bucket-{idx}")
        await provisioner.provision_source(source.id)
        ids.append(source.id)
    first, second = sorted(ids)
    for topic in fake.topics.values():
        topic.subscriptions.clear()

    # The failed retry fails again and uses up the time; one ready row is
    # still repaired and the cursor moves past it.
    fake.fail_next["CreateTopic"] = _error(
        "CreateTopic", "OptInRequired", retryable=False
    )
    assert await provisioner.reconcile_converge_batch() == first
    assert await provisioner.reconcile_converge_batch(ready_after_id=first) == second
    assert await provisioner.reconcile_converge_batch(ready_after_id=second) is None
    assert all(len(topic.subscriptions) == 1 for topic in fake.topics.values())


# ----- Batches, backoff, and throttling -----


async def test_work_batch_out_of_time_leaves_the_rest_for_the_next_run(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow batch stops taking new rows at its deadline, so it cannot
    outlast the activity timeout; the next run provisions the rest."""
    ids = [(await new_source(f"bucket-{idx}")).id for idx in range(3)]

    async def _slow_create(_arn: str) -> None:
        await asyncio.sleep(0.2)

    monkeypatch.setattr(managed_sns_service, "WORK_BATCH_SECONDS", 0.1)
    fake.on_create_topic = _slow_create
    await provisioner.reconcile_work_batch()
    statuses = []
    for source_id in ids:
        row = await _row(session, source_id)
        assert row is not None
        statuses.append(row.provisioning_status)
    assert sorted(statuses) == [PENDING, PENDING, READY]

    monkeypatch.setattr(managed_sns_service, "WORK_BATCH_SECONDS", 300)
    fake.on_create_topic = None
    await provisioner.reconcile_work_batch()
    for source_id in ids:
        row = await _row(session, source_id)
        assert row is not None
        assert row.provisioning_status == READY


async def test_work_waits_for_the_retry_backoff_after_an_error(
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source()
    fake.fail_next["CreateTopic"] = _error(
        "CreateTopic", "InternalError", retryable=True
    )
    assert await provisioner.has_pending_work()

    await provisioner.reconcile_work_batch()
    assert not await provisioner.has_pending_work()

    await _age(session, source.id)
    assert await provisioner.has_pending_work()
    await provisioner.reconcile_work_batch()
    row = await _row(session, source.id)
    assert row is not None
    assert row.provisioning_status == READY


async def test_throttling_stops_the_batch_and_skips_the_converge_page(
    fake: FakeManagedSnsClient,
    new_source: NewSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for idx in range(3):
        await new_source(f"throttle-{idx}")
    fake.fail_next["CreateTopic"] = _error("CreateTopic", "Throttling", retryable=True)
    monkeypatch.setattr(
        managed_sns_reconciler, "_provisioner", lambda: ManagedSnsProvisioner(fake)
    )

    result = await reconcile_managed_sns_batch(
        ReconcileBatchRequest(periodic=True, ready_after_id=str(uuid.UUID(int=7)))
    )
    assert result.throttled
    # One CreateTopic, then stop: no further sources and no converge page.
    assert [name for name, _ in fake.calls] == ["CreateTopic"]
    assert result.ready_cursor == str(uuid.UUID(int=7))


async def test_throttling_mid_page_resumes_after_the_last_finished_source(
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    ids = []
    for idx in range(3):
        source = await new_source(f"page-{idx}")
        await provisioner.provision_source(source.id)
        ids.append(source.id)
    first, second = sorted(ids)[:2]
    second_arn = (
        f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{managed_topic_name(second)}"
    )
    real_list = fake.list_subscriptions_by_topic

    async def _throttle_second(
        *, region: str, topic_arn: str
    ) -> list[SnsSubscription] | None:
        if topic_arn == second_arn:
            raise _error("ListSubscriptionsByTopic", "Throttled", retryable=True)
        return await real_list(region=region, topic_arn=topic_arn)

    fake.list_subscriptions_by_topic = _throttle_second
    assert await provisioner.reconcile_converge_batch() == first
    assert provisioner.throttled


async def test_activities_do_nothing_when_feature_disabled(
    service: TriggersService,
    session: AsyncSession,
    new_source: NewSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = await new_source()
    await service.delete_event_source(source.id)
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", False)

    assert await wait_for_managed_sns_work() == "disabled"
    request = ReconcileBatchRequest(periodic=True, ready_after_id=str(source.id))
    result = await reconcile_managed_sns_batch(request)
    # A cursor would make the workflow call the activity again at once.
    assert result == ReconcileBatchResult()
    assert await _row(session, source.id) is not None


# ----- Delete guards -----


async def test_workspace_and_org_delete_refused_while_managed_sources_exist(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
    new_source: NewSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused for live and deleting rows, from an org-scoped RLS context, on
    the caller's own connection, without leaving the RLS bypass on."""
    # A second workspace, so the "last workspace" check does not refuse first.
    session.add(
        Workspace(name="second-ws", organization_id=svc_workspace.organization_id)
    )
    await session.commit()
    source = await new_source()

    def _no_second_session() -> Any:
        pytest.fail("Delete guard must not check out a second DB session")

    monkeypatch.setattr(
        managed_sns_service,
        "get_async_session_bypass_rls_context_manager",
        _no_second_session,
    )
    monkeypatch.setattr(
        org_management,
        "get_async_session_bypass_rls_context_manager",
        _no_second_session,
    )
    org_role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=svc_workspace.organization_id,
        workspace_id=None,
        scopes=ADMIN_SCOPES,
    )
    workspaces = WorkspaceService(session=session, role=org_role)
    org = await session.get(Organization, svc_workspace.organization_id)
    assert org is not None

    async def _bypass() -> str | None:
        return await session.scalar(
            text("SELECT current_setting('app.rls_bypass', true)")
        )

    for deleting in (False, True):
        if deleting:
            await service.delete_event_source(source.id)
        await set_rls_context(session, org_id=org.id, workspace_id=None, bypass=False)
        with pytest.raises(TracecatManagementError, match="managed SNS event sources"):
            await workspaces.delete_workspace(svc_workspace.id)
        assert await _bypass() == "off"
        with pytest.raises(TracecatValidationError, match="managed SNS event sources"):
            await delete_organization_with_cleanup(
                session, organization=org, operator_user_id=None
            )
        assert await _bypass() == "off"


async def test_delete_guard_sees_rows_that_rls_hides_from_an_org_scoped_caller(
    session: AsyncSession, svc_workspace: Workspace, new_source: NewSource
) -> None:
    """The test schema has no RLS, so this applies the production policy and
    reads as a non-superuser; the rollback at the end undoes both."""
    source = await new_source()
    db_role = f"managed_sns_guard_{uuid.uuid4().hex[:8]}"
    for statement in enable_workspace_table_rls("event_source").split(";"):
        if statement.strip():
            await session.execute(text(statement))
    await session.execute(text(f'CREATE ROLE "{db_role}"'))
    await session.execute(text(f'GRANT SELECT ON TABLE event_source TO "{db_role}"'))
    await session.execute(text(f'SET ROLE "{db_role}"'))
    try:
        await set_rls_context(
            session,
            org_id=svc_workspace.organization_id,
            workspace_id=None,
            bypass=False,
        )
        hidden = await session.scalar(
            with_deleted(select(EventSource.id).where(EventSource.id == source.id))
        )
        assert hidden is None
        assert await managed_sns_service.has_managed_sns_sources(
            session, [svc_workspace.id]
        )
        bypass = await session.scalar(
            text("SELECT current_setting('app.rls_bypass', true)")
        )
        assert bypass == "off"
    finally:
        await session.execute(text("RESET ROLE"))
        await session.rollback()


# ----- Ingest and confirmation -----


async def test_unready_source_with_a_topic_answers_retryable(
    session: AsyncSession, provisioner: ManagedSnsProvisioner, new_source: NewSource
) -> None:
    """An edit puts an online source back to pending; its working topic must
    get a retryable 503, not a final 409 that drops events."""
    source = await new_source(status=TriggerStatus.ONLINE)
    await provisioner.provision_source(source.id)
    row = await _row(session, source.id)
    assert row is not None

    def _ingest_source(
        status: TriggerStatus, provisioning: ProvisioningStatus
    ) -> IngestSource:
        return IngestSource(
            id=source.id,
            workspace_id=source.workspace_id,
            organization_id=uuid.uuid4(),
            kind=EventSourceKind.AWS_SNS_MANAGED,
            status=status,
            provisioning_status=provisioning,
            pin_key="topic_arn",
            pin_value=row.config["topic_arn"],
            config=row.config,
        )

    for provisioning in (ProvisioningStatus.PENDING, ProvisioningStatus.FAILED):
        with pytest.raises(IngestError) as exc_info:
            ingest_service.require_online(
                _ingest_source(TriggerStatus.ONLINE, provisioning)
            )
        assert exc_info.value.code is IngestErrorCode.UNAVAILABLE
    with pytest.raises(IngestError) as offline:
        ingest_service.require_online(
            _ingest_source(TriggerStatus.OFFLINE, ProvisioningStatus.PENDING)
        )
    assert offline.value.code is IngestErrorCode.SOURCE_OFFLINE


async def test_confirm_subscription_signs_and_authenticates_unsubscribe_for_managed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeSns:
        async def __aenter__(self) -> _FakeSns:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def confirm_subscription(self, **kwargs: Any) -> dict[str, str]:
            captured["kwargs"] = kwargs
            return {"SubscriptionArn": f"{kwargs['TopicArn']}:sub-1"}

    class _FakeSession:
        def client(
            self, service_name: str, *, region_name: str, config: Any
        ) -> _FakeSns:
            captured["signature_version"] = config.signature_version
            return _FakeSns()

    monkeypatch.setattr(sns_confirm.aioboto3, "Session", _FakeSession)
    topic = SnsTopic.parse(
        f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{TOPIC_PREFIX}abc"
    )

    arn = await sns_confirm.confirm_subscription(
        topic=topic, token="tok", authenticated=True
    )
    assert arn == f"{topic.arn}:sub-1"
    assert captured["signature_version"] is None
    assert captured["kwargs"] == {
        "TopicArn": topic.arn,
        "Token": "tok",
        "AuthenticateOnUnsubscribe": "true",
    }

    await sns_confirm.confirm_subscription(
        topic=topic, token="tok", authenticated=False
    )
    assert captured["signature_version"] is UNSIGNED
    assert captured["kwargs"] == {"TopicArn": topic.arn, "Token": "tok"}


# ----- Secrets never logged -----


async def test_logs_and_errors_never_contain_the_endpoint_token(
    service: TriggersService,
    session: AsyncSession,
    fake: FakeManagedSnsClient,
    provisioner: ManagedSnsProvisioner,
    new_source: NewSource,
) -> None:
    source = await new_source()
    fake.fail_next["Subscribe"] = _error(
        "Subscribe", "AuthorizationError", retryable=False
    )
    logged: list[str] = []

    def _capture(msg: str, **kwargs: Any) -> None:
        logged.append(f"{msg} {kwargs}")

    with (
        patch.object(managed_sns_service.logger, "info", side_effect=_capture),
        patch.object(managed_sns_service.logger, "warning", side_effect=_capture),
        patch.object(managed_sns_service.logger, "error", side_effect=_capture),
    ):
        await provisioner.provision_source(source.id)
        row = await _row(session, source.id)
        assert row is not None
        assert source.endpoint_token not in (row.provisioning_error or "")
        await service.delete_event_source(source.id)
        await provisioner.teardown_source(source.id)

    assert any(e.startswith("Managed SNS provisioning failed") for e in logged)
    assert any(e.startswith("Tore down managed SNS event source") for e in logged)
    for entry in logged:
        assert source.endpoint_token not in entry
        assert "/ingest/sns/" not in entry

    raw = ClientError(
        {
            "Error": {
                "Code": "InvalidParameter",
                "Message": f"Invalid endpoint {PUBLIC_API_URL}/ingest/sns/super-secret-token",
            }
        },
        "Subscribe",
    )
    wrapped = managed_sns_client._wrap_client_error("Subscribe", raw)
    assert (wrapped.code, wrapped.retryable) == ("InvalidParameter", False)
    assert "super-secret-token" not in str(wrapped)


# ----- The real aioboto3 client -----


async def test_aioboto3_client_heartbeats_before_each_call_within_granted_actions() -> (
    None
):
    """Every AWS call is one of the granted actions (no list or tag sweep),
    heartbeats first, and cannot outlast the heartbeat timeout."""
    log: list[str] = []
    sts_regions: list[str] = []
    worst_case_seconds: list[float] = []

    class _FakeApi:
        async def __aenter__(self) -> _FakeApi:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def __getattr__(self, method: str) -> Callable[..., Awaitable[dict[str, Any]]]:
            async def _call(**kwargs: Any) -> dict[str, Any]:
                log.append(method)
                if method in {"unsubscribe", "delete_topic"}:
                    raise ClientError({"Error": {"Code": "NotFound"}}, method)
                if (
                    method == "list_subscriptions_by_topic"
                    and "NextToken" not in kwargs
                ):
                    return {
                        "Subscriptions": [{"SubscriptionArn": "arn:1"}],
                        "NextToken": "p2",
                    }
                return {
                    "TopicArn": f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:t",
                    "Subscriptions": [{"SubscriptionArn": "arn:2"}],
                    "Account": PLATFORM_ACCOUNT,
                    "Arn": f"arn:aws-us-gov:sts::{PLATFORM_ACCOUNT}:assumed-role/w/1",
                }

            return _call

    class _FakeSession:
        def __init__(self, region_name: str | None) -> None:
            self.region_name = region_name

        def client(
            self, service_name: str, *, region_name: str, config: Any
        ) -> _FakeApi:
            if service_name == "sts":
                sts_regions.append(region_name)
            # botocore's total_max_attempts counts every try, the first included.
            attempts = config.retries["total_max_attempts"]
            worst_case_seconds.append(
                attempts * (config.connect_timeout + config.read_timeout)
            )
            return _FakeApi()

    def _beat() -> None:
        log.append("heartbeat")

    client = Aioboto3ManagedSnsClient(
        session=_FakeSession("eu-west-1"),  # ty: ignore[invalid-argument-type]
        heartbeat=_beat,
    )
    arn = await client.create_topic(region="us-east-1", name="t", tags=())
    await client.set_topic_policy(region="us-east-1", topic_arn=arn, policy="{}")
    subs = await client.list_subscriptions_by_topic(region="us-east-1", topic_arn=arn)
    assert subs is not None and [s.subscription_arn for s in subs] == ["arn:1", "arn:2"]
    await client.subscribe(
        region="us-east-1", topic_arn=arn, endpoint="https://x", delivery_policy="{}"
    )
    await client.unsubscribe(region="us-east-1", subscription_arn="arn:1")
    await client.delete_topic(region="us-east-1", topic_arn=arn)
    # STS runs in the worker's own region, or the source's when it has none.
    assert await client.get_caller_identity(
        fallback_region="us-gov-west-1"
    ) == AwsCallerIdentity(partition="aws-us-gov", account_id=PLATFORM_ACCOUNT)
    no_region = Aioboto3ManagedSnsClient(session=_FakeSession(None), heartbeat=_beat)  # ty: ignore[invalid-argument-type]
    await no_region.get_caller_identity(fallback_region="us-gov-west-1")
    assert sts_regions == ["eu-west-1", "us-gov-west-1"]

    granted = {
        "create_topic",
        "set_topic_attributes",
        "list_subscriptions_by_topic",
        "subscribe",
        "unsubscribe",
        "delete_topic",
        "get_caller_identity",
    }
    assert set(log) - {"heartbeat"} == granted
    # Exactly one heartbeat right before every call, listing pages included.
    assert log[0::2] == ["heartbeat"] * (len(log) // 2)
    assert "heartbeat" not in log[1::2]

    heartbeat_timeout = managed_sns_reconciler._HEARTBEAT_TIMEOUT
    assert set(worst_case_seconds) == {managed_sns_client.MAX_CALL_SECONDS}
    assert managed_sns_client.MAX_CALL_SECONDS < heartbeat_timeout.total_seconds() / 2


def test_fallback_region_handles_missing_and_non_string_values() -> None:
    from tracecat.triggers.managed_sns.service import _fallback_region

    assert _fallback_region(EventSource(config={"region": "us-west-2"})) == "us-west-2"
    assert _fallback_region(EventSource(config={"region": None})) == ""
    assert _fallback_region(EventSource(config={"region": 123})) == ""
    assert _fallback_region(EventSource(config={})) == ""
