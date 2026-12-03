"""Unit tests for managed SNS event sources: validation, provisioning, teardown, and reconciliation."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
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
from tracecat.db.rls import set_rls_context, temporary_rls_bypass
from tracecat.db.soft_delete import with_deleted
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
from tracecat.triggers.managed_sns import reconciler as managed_sns_reconciler
from tracecat.triggers.managed_sns import service as managed_sns_service
from tracecat.triggers.managed_sns.client import (
    Aioboto3ManagedSnsClient,
    ManagedSnsClientError,
    SnsSubscription,
    SnsTopicAttributes,
)
from tracecat.triggers.managed_sns.policy import (
    MANAGED_SNS_DELIVERY_POLICY,
    ProvisionOutcome,
    ReconcileReadyOutcome,
    TeardownOutcome,
    build_managed_topic_policy,
    is_managed_topic_arn,
    managed_topic_name,
    managed_topic_tags,
)
from tracecat.triggers.managed_sns.reconciler import (
    ReconcileBatchRequest,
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
from tracecat.workspaces import service as workspaces_service
from tracecat.workspaces.service import WorkspaceService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

PLATFORM_ACCOUNT = "999988887777"
CUSTOMER_ACCOUNT = "123456789012"
OTHER_ACCOUNT = "210987654321"
PUBLIC_API_URL = "https://app.tracecat.example/api"
TOPIC_PREFIX = "tracecat-test-ingest-"


@dataclass
class _TopicRecord:
    arn: str
    region: str
    name: str
    tags: tuple[tuple[str, str], ...]
    policy: str | None = None
    subscriptions: list[SnsSubscription] = field(default_factory=list)


class FakeManagedSnsClient:
    """In-memory stub of the 8 worker SNS actions (+ STS identity) with fault injection."""

    def __init__(
        self, *, account_id: str = PLATFORM_ACCOUNT, partition: str = "aws"
    ) -> None:
        self.account_id = account_id
        self.partition = partition
        self.topics: dict[str, _TopicRecord] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_next: dict[str, ManagedSnsClientError] = {}
        self.auto_confirm_subscriptions: bool = False
        self.on_create_topic: Any = None
        self.on_subscribe: Any = None
        self.on_delete_topic: Any = None

    def _maybe_fail(self, action: str) -> None:
        if exc := self.fail_next.pop(action, None):
            raise exc

    async def create_topic(
        self, *, region: str, name: str, tags: Sequence[tuple[str, str]]
    ) -> str:
        self.calls.append(
            ("CreateTopic", {"region": region, "name": name, "tags": tuple(tags)})
        )
        self._maybe_fail("CreateTopic")
        arn = f"arn:{self.partition}:sns:{region}:{self.account_id}:{name}"
        if arn not in self.topics:
            self.topics[arn] = _TopicRecord(
                arn=arn, region=region, name=name, tags=tuple(tags)
            )
        if self.on_create_topic is not None:
            await self.on_create_topic(arn)
        return arn

    async def get_topic_attributes(
        self, *, region: str, topic_arn: str
    ) -> SnsTopicAttributes | None:
        self.calls.append(
            ("GetTopicAttributes", {"region": region, "topic_arn": topic_arn})
        )
        self._maybe_fail("GetTopicAttributes")
        record = self.topics.get(topic_arn)
        if record is None:
            return None
        return SnsTopicAttributes(policy=record.policy)

    async def set_topic_attributes(
        self,
        *,
        region: str,
        topic_arn: str,
        attribute_name: str,
        attribute_value: str,
    ) -> None:
        self.calls.append(
            (
                "SetTopicAttributes",
                {
                    "region": region,
                    "topic_arn": topic_arn,
                    "attribute_name": attribute_name,
                    "attribute_value": attribute_value,
                },
            )
        )
        self._maybe_fail("SetTopicAttributes")
        record = self.topics.get(topic_arn)
        if record is None:
            raise ManagedSnsClientError(
                action="SetTopicAttributes", code="NotFound", retryable=False
            )
        if attribute_name == "Policy":
            record.policy = attribute_value

    async def list_subscriptions_by_topic(
        self, *, region: str, topic_arn: str
    ) -> list[SnsSubscription] | None:
        self.calls.append(
            ("ListSubscriptionsByTopic", {"region": region, "topic_arn": topic_arn})
        )
        self._maybe_fail("ListSubscriptionsByTopic")
        record = self.topics.get(topic_arn)
        if record is None:
            return None
        return list(record.subscriptions)

    async def subscribe(
        self,
        *,
        region: str,
        topic_arn: str,
        endpoint: str,
        delivery_policy: str,
    ) -> str:
        self.calls.append(
            (
                "Subscribe",
                {
                    "region": region,
                    "topic_arn": topic_arn,
                    "endpoint": endpoint,
                    "delivery_policy": delivery_policy,
                },
            )
        )
        self._maybe_fail("Subscribe")
        record = self.topics.get(topic_arn)
        if record is None:
            raise ManagedSnsClientError(
                action="Subscribe", code="NotFound", retryable=False
            )
        # AWS SNS Subscribe(ReturnSubscriptionArn=True) always returns a real
        # subscription ARN even while ListSubscriptionsByTopic reports
        # PendingConfirmation until ConfirmSubscription succeeds.
        returned_arn = f"{topic_arn}:{uuid.uuid4()}"
        stored_arn = (
            returned_arn if self.auto_confirm_subscriptions else "PendingConfirmation"
        )
        record.subscriptions.append(
            SnsSubscription(
                subscription_arn=stored_arn, protocol="https", endpoint=endpoint
            )
        )
        if self.on_subscribe is not None:
            await self.on_subscribe(topic_arn, returned_arn)
        return returned_arn

    async def unsubscribe(self, *, region: str, subscription_arn: str) -> None:
        self.calls.append(
            ("Unsubscribe", {"region": region, "subscription_arn": subscription_arn})
        )
        self._maybe_fail("Unsubscribe")
        for record in self.topics.values():
            record.subscriptions = [
                sub
                for sub in record.subscriptions
                if sub.subscription_arn != subscription_arn
            ]

    async def delete_topic(self, *, region: str, topic_arn: str) -> None:
        self.calls.append(("DeleteTopic", {"region": region, "topic_arn": topic_arn}))
        self._maybe_fail("DeleteTopic")
        self.topics.pop(topic_arn, None)
        if self.on_delete_topic is not None:
            await self.on_delete_topic(topic_arn)

    async def get_caller_identity(
        self, *, fallback_region: str | None = None
    ) -> tuple[str, str]:
        self.calls.append(("GetCallerIdentity", {"fallback_region": fallback_region}))
        self._maybe_fail("GetCallerIdentity")
        return (self.partition, self.account_id)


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
    async def _session_cm() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        managed_sns_service, "get_async_session_bypass_rls_context_manager", _session_cm
    )


@pytest.fixture
def managed_sns_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", True)
    monkeypatch.setattr(
        config, "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", ("us-east-1", "eu-west-1")
    )
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_TOPIC_PREFIX", TOPIC_PREFIX)
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", 25)
    monkeypatch.setattr(config, "TRACECAT__PUBLIC_API_URL", PUBLIC_API_URL)


@pytest.fixture
def service(session: AsyncSession, svc_role: Role) -> TriggersService:
    return TriggersService(session, svc_role)


# ----- Schema & API validation / refusals -----


def test_managed_config_normalizes_bucket_and_region_and_ignores_topic_arn() -> None:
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
    assert cfg.bucket == "customer-logs"
    assert cfg.aws_account_id == CUSTOMER_ACCOUNT
    assert cfg.region == "us-east-1"
    assert not hasattr(cfg, "topic_arn")

    # Bucket ARN in another partition than region is rejected.
    with pytest.raises(ValidationError, match="another AWS partition"):
        AwsSnsManagedSourceConfig.model_validate(
            {
                "kind": "aws_sns_managed",
                "bucket": "arn:aws-cn:s3:::customer-logs",
                "aws_account_id": CUSTOMER_ACCOUNT,
                "region": "us-east-1",
            }
        )
    # Matching partition (e.g. GovCloud) is accepted.
    gov_cfg = AwsSnsManagedSourceConfig.model_validate(
        {
            "kind": "aws_sns_managed",
            "bucket": "arn:aws-us-gov:s3:::customer-logs",
            "aws_account_id": CUSTOMER_ACCOUNT,
            "region": "us-gov-west-1",
        }
    )
    assert gov_cfg.bucket == "customer-logs"
    assert gov_cfg.region == "us-gov-west-1"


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
    }
    payload[field_name] = value
    with pytest.raises(ValidationError):
        AwsSnsManagedSourceConfig.model_validate(payload)


async def test_create_refused_when_feature_disabled(
    service: TriggersService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", False)
    with pytest.raises(TriggerError) as exc_info:
        await service.create_event_source(
            EventSourceCreate(name="Managed", config=_managed())
        )
    assert exc_info.value.code is TriggerErrorCode.INVALID
    assert "not enabled" in str(exc_info.value).lower()


async def test_byo_source_unaffected_when_feature_disabled(
    service: TriggersService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", False)
    source = await service.create_event_source(
        EventSourceCreate(
            name="BYO",
            config=AwsSnsSourceConfig(
                kind=EventSourceKind.AWS_SNS,
                topic_arn=f"arn:aws:sns:us-east-1:{CUSTOMER_ACCOUNT}:byo-topic",
            ),
        )
    )
    assert source.provisioning_status == ProvisioningStatus.READY.value
    read = read_event_source(source, service.role)
    assert read.endpoint_url is not None


async def test_create_refused_when_region_not_allowed(
    service: TriggersService,
    managed_sns_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(TriggerError) as exc_info:
        await service.create_event_source(
            EventSourceCreate(
                name="Disallowed region", config=_managed(region="ap-southeast-1")
            )
        )
    assert exc_info.value.code is TriggerErrorCode.INVALID
    assert "ap-southeast-1" in str(exc_info.value)
    assert "us-east-1" in str(exc_info.value)

    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", ())
    with pytest.raises(TriggerError) as empty_exc:
        await service.create_event_source(
            EventSourceCreate(name="No regions", config=_managed(region="us-east-1"))
        )
    assert empty_exc.value.code is TriggerErrorCode.INVALID
    assert "No regions are enabled" in str(empty_exc.value)


async def test_create_refused_at_workspace_cap_including_deleting_rows(
    service: TriggersService,
    managed_sns_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", 2)
    first = await service.create_event_source(
        EventSourceCreate(name="S1", config=_managed(bucket="bucket-one"))
    )
    await service.create_event_source(
        EventSourceCreate(name="S2", config=_managed(bucket="bucket-two"))
    )

    with pytest.raises(TriggerError) as exc_info:
        await service.create_event_source(
            EventSourceCreate(name="S3", config=_managed(bucket="bucket-three"))
        )
    assert exc_info.value.code is TriggerErrorCode.CONFLICT
    assert "limit of 2" in str(exc_info.value)

    # Deleting marks the row deleting; it still counts until AWS teardown completes.
    await service.delete_event_source(first.id)
    with pytest.raises(TriggerError) as still_capped:
        await service.create_event_source(
            EventSourceCreate(name="S3", config=_managed(bucket="bucket-three"))
        )
    assert still_capped.value.code is TriggerErrorCode.CONFLICT

    # Once teardown finishes removing the row, a new managed source is allowed.
    fake = FakeManagedSnsClient()
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.teardown_source(first.id) is TeardownOutcome.TORN_DOWN

    third = await service.create_event_source(
        EventSourceCreate(name="S3", config=_managed(bucket="bucket-three"))
    )
    assert third.provisioning_status == ProvisioningStatus.PENDING.value


async def test_managed_read_hides_endpoint_url_and_exposes_read_only_topic_arn(
    service: TriggersService, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Managed", config=_managed())
    )
    assert source.provisioning_status == ProvisioningStatus.PENDING.value
    read = read_event_source(source, service.role)
    assert read.endpoint_url is None
    assert isinstance(read.config, AwsSnsManagedSourceConfigRead)
    assert read.config.topic_arn is None

    # Object storage triggers can bind immediately while provisioning is pending.
    trigger = await service.create_trigger(
        TriggerCreate(
            name="On upload",
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE,
                source_id=source.id,
                key_prefix="logs/",
            ),
        )
    )
    assert trigger.kind == TriggerKind.OBJECT_STORAGE.value


async def test_update_managed_source_policy_preserves_topic_arn_and_forbids_region_change(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Managed", config=_managed())
    )
    fake = FakeManagedSnsClient()
    fake.auto_confirm_subscriptions = True
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    await session.refresh(source)
    original_topic_arn = source.config["topic_arn"]
    assert source.subscription_status == SubscriptionStatus.PENDING.value
    # Once SNS confirms, reconciliation syncs DB status to confirmed.
    assert (
        await provisioner.reconcile_ready_source(source.id)
        is ReconcileReadyOutcome.REPAIRED
    )
    await session.refresh(source)
    assert source.subscription_status == SubscriptionStatus.CONFIRMED.value

    # Changing region is refused.
    with pytest.raises(TriggerError) as region_exc:
        await service.update_event_source(
            source.id, EventSourceUpdate(config=_managed(region="eu-west-1"))
        )
    assert region_exc.value.code is TriggerErrorCode.INVALID

    # Changing bucket/account preserves topic_arn & subscription and re-queues provisioning.
    updated = await service.update_event_source(
        source.id,
        EventSourceUpdate(
            config=_managed(bucket="new-bucket", aws_account_id=OTHER_ACCOUNT)
        ),
    )
    assert updated.config["topic_arn"] == original_topic_arn
    assert updated.provisioning_status == ProvisioningStatus.PENDING.value
    assert updated.subscription_status == SubscriptionStatus.CONFIRMED.value

    # Provisioner updates policy without creating a second topic.
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    assert len(fake.topics) == 1
    stored_policy = orjson.loads(fake.topics[original_topic_arn].policy or "{}")
    assert stored_policy == build_managed_topic_policy(
        topic_arn=original_topic_arn,
        bucket="new-bucket",
        aws_account_id=OTHER_ACCOUNT,
    )


# ----- Provisioning happy path, topic policy, crash-and-retry -----


async def test_provision_happy_path_topic_policy_tags_and_delivery_policy(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Prod logs", config=_managed())
    )
    fake = FakeManagedSnsClient()
    provisioner = ManagedSnsProvisioner(fake)

    outcome = await provisioner.provision_source(source.id)
    assert outcome is ProvisionOutcome.PROVISIONED

    await session.refresh(source)
    expected_name = managed_topic_name(source.id)
    expected_arn = f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{expected_name}"
    assert source.provisioning_status == ProvisioningStatus.READY.value
    assert source.provisioning_error is None
    assert source.config["topic_arn"] == expected_arn
    assert is_managed_topic_arn(expected_arn, source_id=source.id)

    record = fake.topics[expected_arn]
    assert record.tags == managed_topic_tags(
        source_id=source.id, workspace_id=source.workspace_id
    )
    policy = orjson.loads(record.policy or "{}")
    assert policy == {
        "Version": "2012-10-17",
        "Id": "tracecat-managed-sns-policy",
        "Statement": [
            {
                "Sid": "AllowConfiguredS3BucketPublish",
                "Effect": "Allow",
                "Principal": {"Service": "s3.amazonaws.com"},
                "Action": "sns:Publish",
                "Resource": expected_arn,
                "Condition": {
                    "ArnEquals": {"aws:SourceArn": "arn:aws:s3:::customer-logs"},
                    "StringEquals": {"aws:SourceAccount": CUSTOMER_ACCOUNT},
                },
            }
        ],
    }

    expected_endpoint = event_source_endpoint_url(
        EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
    )
    assert len(record.subscriptions) == 1
    assert record.subscriptions[0].protocol == "https"
    assert record.subscriptions[0].endpoint == expected_endpoint
    subscribe_calls = [c for c in fake.calls if c[0] == "Subscribe"]
    assert len(subscribe_calls) == 1
    assert subscribe_calls[0][1]["delivery_policy"] == MANAGED_SNS_DELIVERY_POLICY


@pytest.mark.parametrize(
    "fail_action",
    ["CreateTopic", "SetTopicAttributes", "ListSubscriptionsByTopic", "Subscribe"],
)
async def test_crash_and_retry_at_each_provisioning_step_never_creates_two_topics(
    service: TriggersService,
    session: AsyncSession,
    managed_sns_enabled: None,
    fail_action: str,
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name=f"Retry {fail_action}", config=_managed())
    )
    fake = FakeManagedSnsClient()
    fake.fail_next[fail_action] = ManagedSnsClientError(
        action=fail_action, code="ServiceUnavailable", retryable=True
    )
    provisioner = ManagedSnsProvisioner(fake)

    first_outcome = await provisioner.provision_source(source.id)
    assert first_outcome is ProvisionOutcome.RETRYING
    await session.refresh(source)
    assert source.provisioning_status == ProvisioningStatus.PENDING.value
    assert source.provisioning_error is not None
    assert "Temporary AWS SNS error" in source.provisioning_error

    # Retry converges to READY and creates exactly one topic.
    second_outcome = await provisioner.provision_source(source.id)
    assert second_outcome is ProvisionOutcome.PROVISIONED
    await session.refresh(source)
    assert source.provisioning_status == ProvisioningStatus.READY.value
    assert source.provisioning_error is None
    assert len(fake.topics) == 1


async def test_crash_after_create_topic_before_db_persist_is_idempotent(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Crash mid-create", config=_managed())
    )
    fake = FakeManagedSnsClient()
    # Pre-populate AWS as if CreateTopic succeeded right before the worker died
    # prior to saving topic_arn to PostgreSQL.
    precreated_arn = await fake.create_topic(
        region="us-east-1",
        name=managed_topic_name(source.id),
        tags=managed_topic_tags(source_id=source.id, workspace_id=source.workspace_id),
    )
    assert source.config.get("topic_arn") is None

    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    await session.refresh(source)
    assert source.config["topic_arn"] == precreated_arn
    assert len(fake.topics) == 1


async def test_permanent_provisioning_error_marks_failed_and_keeps_row_until_teardown(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Denied", config=_managed())
    )
    fake = FakeManagedSnsClient()
    fake.fail_next["CreateTopic"] = ManagedSnsClientError(
        action="CreateTopic", code="OptInRequired", retryable=False
    )
    provisioner = ManagedSnsProvisioner(fake)

    assert await provisioner.provision_source(source.id) is ProvisionOutcome.FAILED
    await session.refresh(source)
    assert source.provisioning_status == ProvisioningStatus.FAILED.value
    assert source.provisioning_error is not None
    assert "us-east-1" in source.provisioning_error
    assert "not enabled" in source.provisioning_error.lower()

    # Periodic reconciler retries failed rows and converges once fixed.
    await session.execute(
        update(EventSource)
        .where(EventSource.id == source.id)
        .values(updated_at=datetime.now(UTC) - timedelta(minutes=5))
    )
    await session.commit()
    summary = await provisioner.reconcile_converge_batch()
    assert summary.provisioned == 1
    await session.refresh(source)
    assert source.provisioning_status == ProvisioningStatus.READY.value
    assert source.provisioning_error is None


async def test_concurrent_delete_during_create_topic_still_persists_arn_for_teardown(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Race delete", config=_managed())
    )
    fake = FakeManagedSnsClient()

    async def _delete_mid_create(_arn: str) -> None:
        await service.delete_event_source(source.id)

    fake.on_create_topic = _delete_mid_create
    provisioner = ManagedSnsProvisioner(fake)

    # Provision aborts cleanly after saving topic_arn onto the deleting row.
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.SKIPPED
    row = await session.scalar(
        with_deleted(select(EventSource).where(EventSource.id == source.id))
    )
    assert row is not None
    assert row.provisioning_status == ProvisioningStatus.DELETING.value
    assert row.deleted_at is not None
    assert row.config["topic_arn"] in fake.topics

    # Teardown now sees topic_arn, deletes the topic, and removes the row.
    assert await provisioner.teardown_source(source.id) is TeardownOutcome.TORN_DOWN
    assert fake.topics == {}
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == source.id))
        )
        is None
    )


# ----- Teardown & prefix bounds -----


async def test_teardown_unsubscribes_deletes_topic_then_removes_row(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Teardown", config=_managed())
    )
    fake = FakeManagedSnsClient()
    fake.auto_confirm_subscriptions = True
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    await session.refresh(source)
    topic_arn = source.config["topic_arn"]
    # Also seed a PendingConfirmation subscription to verify it is skipped.
    fake.topics[topic_arn].subscriptions.append(
        SnsSubscription(
            subscription_arn="PendingConfirmation",
            protocol="https",
            endpoint="https://app.tracecat.example/api/ingest/sns/other",
        )
    )
    # Seed an outbox row so delete_event_source clears it.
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
    # Soft-deleted row remains until AWS teardown finishes.
    soft_row = await session.scalar(
        with_deleted(select(EventSource).where(EventSource.id == source.id))
    )
    assert soft_row is not None
    assert soft_row.deleted_at is not None
    assert soft_row.provisioning_status == ProvisioningStatus.DELETING.value
    assert (
        await session.scalar(
            select(EventOutbox).where(EventOutbox.source_id == source.id)
        )
        is None
    )

    # First teardown attempt fails on DeleteTopic -> row MUST stay in DB.
    fake.fail_next["DeleteTopic"] = ManagedSnsClientError(
        action="DeleteTopic", code="InternalError", retryable=True
    )
    assert await provisioner.teardown_source(source.id) is TeardownOutcome.RETRYING
    still_there = await session.scalar(
        with_deleted(select(EventSource).where(EventSource.id == source.id))
    )
    assert still_there is not None
    assert still_there.provisioning_error is not None

    # Second attempt succeeds -> topic gone and DB row removed.
    assert await provisioner.teardown_source(source.id) is TeardownOutcome.TORN_DOWN
    assert topic_arn not in fake.topics
    assert any(c[0] == "Unsubscribe" for c in fake.calls)
    assert any(c[0] == "DeleteTopic" for c in fake.calls)
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == source.id))
        )
        is None
    )


async def test_teardown_and_reconcile_refuse_topics_outside_prefix(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    foreign_arn = f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:other-team-topic"
    source = await service.create_event_source(
        EventSourceCreate(name="Tampered", config=_managed())
    )
    source.provisioning_status = ProvisioningStatus.READY.value
    source.config = {**source.config, "topic_arn": foreign_arn}
    await session.commit()

    fake = FakeManagedSnsClient()
    fake.topics[foreign_arn] = _TopicRecord(
        arn=foreign_arn, region="us-east-1", name="other-team-topic", tags=()
    )
    provisioner = ManagedSnsProvisioner(fake)

    # Reconcile must not touch foreign topic.
    assert (
        await provisioner.reconcile_ready_source(source.id)
        is ReconcileReadyOutcome.SKIPPED
    )
    assert fake.calls == []
    assert foreign_arn in fake.topics

    # Teardown must not touch foreign topic or remove row.
    await service.delete_event_source(source.id)
    assert await provisioner.teardown_source(source.id) is TeardownOutcome.SKIPPED
    assert fake.calls == []
    assert foreign_arn in fake.topics
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == source.id))
        )
        is not None
    )


# ----- Reconciler: missing subscription repair, drift, pagination, bounds -----


async def test_reconciler_repairs_missing_subscription_and_policy_drift(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Self-heal", config=_managed())
    )
    fake = FakeManagedSnsClient()
    fake.auto_confirm_subscriptions = True
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    assert (
        await provisioner.reconcile_ready_source(source.id)
        is ReconcileReadyOutcome.REPAIRED
    )
    await session.refresh(source)
    topic_arn = source.config["topic_arn"]
    assert source.subscription_status == SubscriptionStatus.CONFIRMED.value

    # Simulate out-of-band subscription deletion and policy drift in AWS.
    fake.topics[topic_arn].subscriptions.clear()
    fake.topics[topic_arn].policy = '{"Version":"2012-10-17","Statement":[]}'

    outcome = await provisioner.reconcile_ready_source(source.id)
    assert outcome is ReconcileReadyOutcome.REPAIRED

    await session.refresh(source)
    assert source.subscription_status == SubscriptionStatus.PENDING.value
    assert source.subscription_ref is None
    assert len(fake.topics[topic_arn].subscriptions) == 1
    assert orjson.loads(
        fake.topics[topic_arn].policy or "{}"
    ) == build_managed_topic_policy(
        topic_arn=topic_arn, bucket="customer-logs", aws_account_id=CUSTOMER_ACCOUNT
    )


async def test_reconciler_converge_batch_paginates_all_ready_sources(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    fake = FakeManagedSnsClient()
    fake.auto_confirm_subscriptions = True
    provisioner = ManagedSnsProvisioner(fake, converge_batch_size=2)

    source_ids: list[uuid.UUID] = []
    for idx in range(3):
        src = await service.create_event_source(
            EventSourceCreate(
                name=f"Batch-{idx}", config=_managed(bucket=f"bucket-{idx}")
            )
        )
        assert (
            await provisioner.provision_source(src.id) is ProvisionOutcome.PROVISIONED
        )
        source_ids.append(src.id)

    # Delete subscriptions on all 3 to verify pagination repairs every source.
    for record in fake.topics.values():
        record.subscriptions.clear()

    first_page = await provisioner.reconcile_converge_batch()
    assert first_page.repaired == 2
    assert first_page.next_ready_cursor is not None

    second_page = await provisioner.reconcile_converge_batch(
        ready_after_id=uuid.UUID(first_page.next_ready_cursor)
    )
    assert second_page.repaired == 1
    assert second_page.next_ready_cursor is None


async def test_reconciler_activities_noop_when_feature_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", False)
    assert await wait_for_managed_sns_work() == "disabled"
    summary = await reconcile_managed_sns_batch(
        ReconcileBatchRequest(include_periodic=True)
    )
    assert summary.total_handled == 0


# ----- Workspace & organization delete protection -----


async def test_delete_workspace_and_org_refused_while_managed_sources_exist(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
    managed_sns_enabled: None,
) -> None:
    # Add a second workspace so delete_workspace does not fail the "at least one
    # workspace" check before reaching the managed SNS guard.
    second_ws = Workspace(
        name="second-ws", organization_id=svc_workspace.organization_id
    )
    session.add(second_ws)
    await session.commit()

    source = await service.create_event_source(
        EventSourceCreate(name="Blocks ws delete", config=_managed())
    )
    org_role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=svc_workspace.organization_id,
        workspace_id=svc_workspace.id,
        scopes=ADMIN_SCOPES,
    )
    ws_service = WorkspaceService(session=session, role=org_role)

    with pytest.raises(TracecatManagementError, match="managed SNS event sources"):
        await ws_service.delete_workspace(svc_workspace.id)

    # Still blocked while the source is in deleting state awaiting AWS teardown.
    await service.delete_event_source(source.id)
    with pytest.raises(TracecatManagementError, match="managed SNS event sources"):
        await ws_service.delete_workspace(svc_workspace.id)

    org = await session.get(Organization, svc_workspace.organization_id)
    assert org is not None
    with pytest.raises(TracecatValidationError, match="managed SNS event sources"):
        await delete_organization_with_cleanup(
            session, organization=org, operator_user_id=None
        )


# ----- Signed ConfirmSubscription -----


async def test_confirm_subscription_uses_signed_client_and_authenticate_on_unsubscribe(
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
            captured["service_name"] = service_name
            captured["region_name"] = region_name
            captured["signature_version"] = config.signature_version
            return _FakeSns()

    monkeypatch.setattr(sns_confirm.aioboto3, "Session", _FakeSession)
    topic = SnsTopic.parse(
        f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{TOPIC_PREFIX}abc"
    )

    arn = await sns_confirm.confirm_subscription(
        topic=topic, token="secret-confirm-token", authenticated=True
    )
    assert arn == f"{topic.arn}:sub-1"
    assert captured["signature_version"] is None
    assert captured["kwargs"] == {
        "TopicArn": topic.arn,
        "Token": "secret-confirm-token",
        "AuthenticateOnUnsubscribe": "true",
    }

    # Bring-your-own remains unsigned and omits AuthenticateOnUnsubscribe.
    captured.clear()
    await sns_confirm.confirm_subscription(
        topic=topic, token="secret-confirm-token", authenticated=False
    )
    assert captured["signature_version"] is UNSIGNED
    assert captured["kwargs"] == {
        "TopicArn": topic.arn,
        "Token": "secret-confirm-token",
    }


# ----- Secret redaction check -----


async def test_logs_and_errors_never_contain_endpoint_token(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="No leak", config=_managed())
    )
    token = source.endpoint_token
    fake = FakeManagedSnsClient()
    fake.fail_next["Subscribe"] = ManagedSnsClientError(
        action="Subscribe", code="AuthorizationError", retryable=False
    )
    provisioner = ManagedSnsProvisioner(fake)

    logged_payloads: list[str] = []

    def _capture(msg: str, **kwargs: Any) -> None:
        logged_payloads.append(f"{msg} {kwargs}")

    with (
        patch(
            "tracecat.triggers.managed_sns.service.logger.info", side_effect=_capture
        ),
        patch(
            "tracecat.triggers.managed_sns.service.logger.warning", side_effect=_capture
        ),
        patch(
            "tracecat.triggers.managed_sns.service.logger.error", side_effect=_capture
        ),
    ):
        assert await provisioner.provision_source(source.id) is ProvisionOutcome.FAILED
        await session.refresh(source)
        assert source.provisioning_error is not None
        assert token not in source.provisioning_error
        await service.delete_event_source(source.id)
        assert await provisioner.teardown_source(source.id) is TeardownOutcome.TORN_DOWN

    assert logged_payloads
    for entry in logged_payloads:
        assert token not in entry
        assert "/ingest/sns/" not in entry


async def test_client_error_wrapping_never_leaks_endpoint_token() -> None:
    """Raw AWS error text containing a secret endpoint URL never enters ManagedSnsClientError."""
    from tracecat.triggers.managed_sns.client import _wrap_client_error

    raw_error = ClientError(
        {
            "Error": {
                "Code": "InvalidParameter",
                "Message": (
                    "Invalid endpoint https://app.tracecat.example/api/ingest/sns/super-secret-token"
                ),
            }
        },
        "Subscribe",
    )
    wrapped = _wrap_client_error("Subscribe", raw_error)
    assert wrapped.code == "InvalidParameter"
    assert wrapped.retryable is False
    assert "super-secret-token" not in str(wrapped)
    assert "/ingest/sns/" not in str(wrapped)


async def test_reconciler_self_heals_deleted_topic_and_syncs_confirmed_subscription(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Self-heal topic", config=_managed())
    )
    fake = FakeManagedSnsClient()
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    await session.refresh(source)
    topic_arn = source.config["topic_arn"]

    # Case 1: SNS confirms out-of-band while DB still says pending -> reconciler syncs.
    expected_endpoint = event_source_endpoint_url(
        EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
    )
    confirmed_sub_arn = f"{topic_arn}:sub-confirmed-1"
    fake.topics[topic_arn].subscriptions = [
        SnsSubscription(
            subscription_arn=confirmed_sub_arn,
            protocol="https",
            endpoint=expected_endpoint,
        )
    ]
    assert (
        await provisioner.reconcile_ready_source(source.id)
        is ReconcileReadyOutcome.REPAIRED
    )
    await session.refresh(source)
    assert source.subscription_status == SubscriptionStatus.CONFIRMED.value
    assert source.subscription_ref == confirmed_sub_arn

    # Case 2: Topic disappears in AWS -> reconciler recreates deterministic topic + policy + sub.
    fake.topics.clear()
    assert (
        await provisioner.reconcile_ready_source(source.id)
        is ReconcileReadyOutcome.REPAIRED
    )
    assert topic_arn in fake.topics
    assert len(fake.topics[topic_arn].subscriptions) == 1


async def test_has_pending_work_respects_retry_backoff(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Backoff", config=_managed())
    )
    fake = FakeManagedSnsClient()
    fake.fail_next["CreateTopic"] = ManagedSnsClientError(
        action="CreateTopic", code="Throttling", retryable=True
    )
    provisioner = ManagedSnsProvisioner(fake, retry_backoff=timedelta(seconds=60))

    assert await provisioner.has_pending_work() is True
    summary = await provisioner.reconcile_work_batch()
    assert summary.retrying == 1

    # Immediately after an error, backoff suppresses hot-spinning.
    assert await provisioner.has_pending_work() is False

    # Once updated_at ages past retry_backoff, work is picked up again.
    await session.execute(
        update(EventSource)
        .where(EventSource.id == source.id)
        .values(updated_at=datetime.now(UTC) - timedelta(seconds=120))
    )
    await session.commit()
    assert await provisioner.has_pending_work() is True
    retry_summary = await provisioner.reconcile_work_batch()
    assert retry_summary.provisioned == 1


async def test_concurrent_config_update_during_provision_does_not_mark_stale_ready(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    source = await service.create_event_source(
        EventSourceCreate(name="Race update", config=_managed(bucket="bucket-a"))
    )
    fake = FakeManagedSnsClient()

    async def _update_mid_create(_arn: str) -> None:
        await service.update_event_source(
            source.id, EventSourceUpdate(config=_managed(bucket="bucket-b"))
        )

    fake.on_create_topic = _update_mid_create
    provisioner = ManagedSnsProvisioner(fake)

    # CAS refuses to mark READY because bucket changed to bucket-b mid-flight.
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.SKIPPED
    await session.refresh(source)
    assert source.provisioning_status == ProvisioningStatus.PENDING.value
    assert source.config["bucket"] == "bucket-b"

    # Next pass converges with bucket-b policy.
    fake.on_create_topic = None
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    await session.refresh(source)
    assert source.provisioning_status == ProvisioningStatus.READY.value
    topic_arn = source.config["topic_arn"]
    policy = orjson.loads(fake.topics[topic_arn].policy or "{}")
    assert policy == build_managed_topic_policy(
        topic_arn=topic_arn, bucket="bucket-b", aws_account_id=CUSTOMER_ACCOUNT
    )


async def test_aioboto3_client_uses_only_permitted_actions_and_paginates() -> None:
    recorded_calls: list[str] = []

    class _FakeSnsApi:
        async def __aenter__(self) -> _FakeSnsApi:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def create_topic(self, **kwargs: Any) -> dict[str, str]:
            recorded_calls.append("create_topic")
            return {
                "TopicArn": f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{kwargs['Name']}"
            }

        async def get_topic_attributes(self, **kwargs: Any) -> dict[str, Any]:
            recorded_calls.append("get_topic_attributes")
            raise ClientError({"Error": {"Code": "NotFound"}}, "GetTopicAttributes")

        async def set_topic_attributes(self, **kwargs: Any) -> dict[str, Any]:
            recorded_calls.append("set_topic_attributes")
            return {}

        async def list_subscriptions_by_topic(self, **kwargs: Any) -> dict[str, Any]:
            recorded_calls.append("list_subscriptions_by_topic")
            if "NextToken" not in kwargs:
                return {
                    "Subscriptions": [
                        {
                            "SubscriptionArn": "arn:aws:sns:us-east-1:1:t:1",
                            "Protocol": "https",
                            "Endpoint": "https://a",
                        }
                    ],
                    "NextToken": "page-2",
                }
            return {
                "Subscriptions": [
                    {
                        "SubscriptionArn": "arn:aws:sns:us-east-1:1:t:2",
                        "Protocol": "https",
                        "Endpoint": "https://b",
                    }
                ]
            }

        async def subscribe(self, **kwargs: Any) -> dict[str, str]:
            recorded_calls.append("subscribe")
            assert kwargs["Protocol"] == "https"
            assert kwargs["ReturnSubscriptionArn"] is True
            return {"SubscriptionArn": "PendingConfirmation"}

        async def unsubscribe(self, **kwargs: Any) -> dict[str, Any]:
            recorded_calls.append("unsubscribe")
            raise ClientError({"Error": {"Code": "NotFound"}}, "Unsubscribe")

        async def delete_topic(self, **kwargs: Any) -> dict[str, Any]:
            recorded_calls.append("delete_topic")
            raise ClientError({"Error": {"Code": "NotFound"}}, "DeleteTopic")

    class _FakeStsApi:
        async def __aenter__(self) -> _FakeStsApi:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get_caller_identity(self) -> dict[str, str]:
            recorded_calls.append("get_caller_identity")
            return {
                "Account": PLATFORM_ACCOUNT,
                "Arn": f"arn:aws:sts::{PLATFORM_ACCOUNT}:assumed-role/worker/1",
            }

    sts_regions: list[str] = []

    class _FakeSession:
        def __init__(self, region_name: str | None) -> None:
            self.region_name = region_name

        def client(
            self, service_name: str, *, region_name: str, config: Any
        ) -> _FakeSnsApi | _FakeStsApi:
            assert service_name in {"sns", "sts"}
            if service_name == "sts":
                sts_regions.append(region_name)
                return _FakeStsApi()
            assert region_name == "us-east-1"
            return _FakeSnsApi()

    # Prefers worker's own region over fallback_region.
    client = Aioboto3ManagedSnsClient(session=_FakeSession("eu-west-1"))  # type: ignore[arg-type]
    assert await client.get_caller_identity(fallback_region="us-gov-west-1") == (
        "aws",
        PLATFORM_ACCOUNT,
    )
    assert sts_regions == ["eu-west-1"]

    # Falls back to fallback_region (e.g. GovCloud) when worker has no region set,
    # and fails with a retryable error when neither is configured.
    no_region_client = Aioboto3ManagedSnsClient(session=_FakeSession(None))  # type: ignore[arg-type]
    assert await no_region_client.get_caller_identity(
        fallback_region="us-gov-west-1"
    ) == ("aws", PLATFORM_ACCOUNT)
    assert sts_regions == ["eu-west-1", "us-gov-west-1"]
    with pytest.raises(ManagedSnsClientError) as missing_region_exc:
        await no_region_client.get_caller_identity()
    assert missing_region_exc.value.code == "MissingRegion"
    assert missing_region_exc.value.retryable is True
    arn = await client.create_topic(
        region="us-east-1",
        name=f"{TOPIC_PREFIX}abc",
        tags=(("tracecat:managed", "true"),),
    )
    assert await client.get_topic_attributes(region="us-east-1", topic_arn=arn) is None
    await client.set_topic_attributes(
        region="us-east-1", topic_arn=arn, attribute_name="Policy", attribute_value="{}"
    )
    subs = await client.list_subscriptions_by_topic(region="us-east-1", topic_arn=arn)
    assert subs is not None and len(subs) == 2
    assert (
        await client.subscribe(
            region="us-east-1",
            topic_arn=arn,
            endpoint="https://app.tracecat.example/api/ingest/sns/tok",
            delivery_policy=MANAGED_SNS_DELIVERY_POLICY,
        )
        == "PendingConfirmation"
    )
    await client.unsubscribe(
        region="us-east-1", subscription_arn="arn:aws:sns:us-east-1:1:t:1"
    )
    await client.delete_topic(region="us-east-1", topic_arn=arn)
    assert set(recorded_calls) == {
        "create_topic",
        "get_topic_attributes",
        "set_topic_attributes",
        "list_subscriptions_by_topic",
        "subscribe",
        "unsubscribe",
        "delete_topic",
        "get_caller_identity",
    }


async def test_crash_after_create_topic_followed_by_delete_still_cleans_up_aws_topic(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    """Crash after CreateTopic before DB persist + user delete must not orphan the topic."""
    source = await service.create_event_source(
        EventSourceCreate(name="Crash then delete", config=_managed())
    )
    fake = FakeManagedSnsClient()
    precreated_arn = await fake.create_topic(
        region="us-east-1",
        name=managed_topic_name(source.id),
        tags=managed_topic_tags(source_id=source.id, workspace_id=source.workspace_id),
    )
    assert source.config.get("topic_arn") is None

    await service.delete_event_source(source.id)
    provisioner = ManagedSnsProvisioner(fake)

    # Transient STS error keeps the deleting row so teardown retries cleanly.
    fake.fail_next["GetCallerIdentity"] = ManagedSnsClientError(
        action="GetCallerIdentity", code="ServiceUnavailable", retryable=True
    )
    assert await provisioner.teardown_source(source.id) is TeardownOutcome.RETRYING
    assert precreated_arn in fake.topics
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == source.id))
        )
        is not None
    )

    # Next teardown derives the deterministic ARN via STS and deletes the AWS topic.
    assert await provisioner.teardown_source(source.id) is TeardownOutcome.TORN_DOWN
    assert fake.topics == {}
    assert any(c[0] == "GetCallerIdentity" for c in fake.calls)
    assert any(
        c[0] == "DeleteTopic" and c[1]["topic_arn"] == precreated_arn
        for c in fake.calls
    )
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == source.id))
        )
        is None
    )


async def test_subscribe_returning_arn_keeps_subscription_pending_until_confirmed(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    """Subscribe(ReturnSubscriptionArn=True) returns an ARN even while pending."""
    source = await service.create_event_source(
        EventSourceCreate(name="Pending sub", config=_managed())
    )
    fake = FakeManagedSnsClient()
    fake.auto_confirm_subscriptions = False
    provisioner = ManagedSnsProvisioner(fake)

    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    await session.refresh(source)
    assert source.provisioning_status == ProvisioningStatus.READY.value
    assert source.subscription_status == SubscriptionStatus.PENDING.value
    assert source.subscription_ref is None


async def test_persist_topic_arn_takes_config_lock_and_update_uses_row_lock(
    service: TriggersService,
    session: AsyncSession,
    managed_sns_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_persist_topic_arn acquires lock_trigger_config and update_event_source locks the row."""
    source = await service.create_event_source(
        EventSourceCreate(name="Lock check", config=_managed())
    )
    locked_workspaces: list[uuid.UUID] = []
    real_lock = managed_sns_service.lock_trigger_config

    async def _recording_lock(sess: AsyncSession, workspace_id: uuid.UUID) -> None:
        locked_workspaces.append(workspace_id)
        await real_lock(sess, workspace_id)

    monkeypatch.setattr(managed_sns_service, "lock_trigger_config", _recording_lock)
    fake = FakeManagedSnsClient()
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    assert source.workspace_id in locked_workspaces

    for_update_flags: list[bool] = []
    real_get = TriggersService.get_event_source

    async def _recording_get(
        self: TriggersService, source_id: uuid.UUID, *, for_update: bool = False
    ) -> EventSource:
        for_update_flags.append(for_update)
        return await real_get(self, source_id, for_update=for_update)

    monkeypatch.setattr(TriggersService, "get_event_source", _recording_get)
    updated = await service.update_event_source(
        source.id, EventSourceUpdate(config=_managed(bucket="updated-bucket"))
    )
    assert for_update_flags == [True]
    assert updated.config["topic_arn"] in fake.topics


async def test_org_and_workspace_delete_guards_use_in_session_rls_bypass(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
    managed_sns_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delete guards toggle RLS bypass on the existing session (no nested pool checkout)."""
    # First verify temporary_rls_bypass toggles and restores app.rls_bypass on
    # both normal exit and exception exit.
    await set_rls_context(
        session,
        org_id=svc_workspace.organization_id,
        workspace_id=None,
        bypass=False,
    )
    assert (
        await session.scalar(text("SELECT current_setting('app.rls_bypass', true)"))
        == "off"
    )
    async with temporary_rls_bypass(session):
        assert (
            await session.scalar(text("SELECT current_setting('app.rls_bypass', true)"))
            == "on"
        )
    assert (
        await session.scalar(text("SELECT current_setting('app.rls_bypass', true)"))
        == "off"
    )
    with pytest.raises(RuntimeError, match="boom"):
        async with temporary_rls_bypass(session):
            assert (
                await session.scalar(
                    text("SELECT current_setting('app.rls_bypass', true)")
                )
                == "on"
            )
            raise RuntimeError("boom")
    assert (
        await session.scalar(text("SELECT current_setting('app.rls_bypass', true)"))
        == "off"
    )

    second_ws = Workspace(
        name="second-ws-rls", organization_id=svc_workspace.organization_id
    )
    session.add(second_ws)
    await session.commit()

    await service.create_event_source(
        EventSourceCreate(name="RLS guard", config=_managed())
    )

    # Forbid nested DB session checkouts (which deadlock under pool_size=1, max_overflow=0).
    def _forbid_nested_session() -> Any:
        pytest.fail("Delete guard must not check out a nested DB session")

    monkeypatch.setattr(
        org_management,
        "get_async_session_bypass_rls_context_manager",
        _forbid_nested_session,
    )
    assert not hasattr(
        workspaces_service, "get_async_session_bypass_rls_context_manager"
    )

    await set_rls_context(
        session,
        org_id=svc_workspace.organization_id,
        workspace_id=None,
        bypass=False,
    )
    org_role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=svc_workspace.organization_id,
        workspace_id=None,
        scopes=ADMIN_SCOPES,
    )
    ws_service = WorkspaceService(session=session, role=org_role)
    with pytest.raises(TracecatManagementError, match="managed SNS event sources"):
        await ws_service.delete_workspace(svc_workspace.id)
    assert (
        await session.scalar(text("SELECT current_setting('app.rls_bypass', true)"))
        == "off"
    )

    org = await session.get(Organization, svc_workspace.organization_id)
    assert org is not None
    with pytest.raises(TracecatValidationError, match="managed SNS event sources"):
        await delete_organization_with_cleanup(
            session, organization=org, operator_user_id=None
        )
    assert (
        await session.scalar(text("SELECT current_setting('app.rls_bypass', true)"))
        == "off"
    )


async def test_subscription_repair_does_not_overwrite_concurrent_confirmation(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    """Fast confirmation callback arriving during Subscribe must not be clobbered to pending."""
    source = await service.create_event_source(
        EventSourceCreate(name="Repair race", config=_managed())
    )
    fake = FakeManagedSnsClient()
    fake.auto_confirm_subscriptions = True
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    assert (
        await provisioner.reconcile_ready_source(source.id)
        is ReconcileReadyOutcome.REPAIRED
    )
    await session.refresh(source)
    topic_arn = source.config["topic_arn"]
    assert source.subscription_status == SubscriptionStatus.CONFIRMED.value

    # Delete subscription out-of-band so reconciler must re-subscribe.
    fake.topics[topic_arn].subscriptions.clear()
    new_confirmed_arn = f"{topic_arn}:fast-confirmed"

    async def _confirm_during_subscribe(_arn: str, _returned_sub_arn: str) -> None:
        # Simulate the API ConfirmSubscription callback landing before Subscribe returns.
        await session.execute(
            update(EventSource)
            .where(EventSource.id == source.id)
            .values(
                subscription_status=SubscriptionStatus.CONFIRMED.value,
                subscription_ref=new_confirmed_arn,
            )
        )
        await session.commit()

    fake.on_subscribe = _confirm_during_subscribe
    assert (
        await provisioner.reconcile_ready_source(source.id)
        is ReconcileReadyOutcome.REPAIRED
    )
    await session.refresh(source)
    assert source.subscription_status == SubscriptionStatus.CONFIRMED.value
    assert source.subscription_ref == new_confirmed_arn


async def test_overlapping_provision_deletes_topic_when_row_removed_and_heartbeats(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    """Overlapping attempt A creating a topic after attempt B deleted the row must delete it."""
    source = await service.create_event_source(
        EventSourceCreate(name="Overlap race", config=_managed())
    )
    fake = FakeManagedSnsClient()
    heartbeats = 0

    def _beat() -> None:
        nonlocal heartbeats
        heartbeats += 1

    async def _hard_delete_mid_create(_arn: str) -> None:
        # Simulate attempt B tearing down and hard-deleting the row while
        # attempt A's CreateTopic call was in flight.
        await session.execute(delete(EventSource).where(EventSource.id == source.id))
        await session.commit()

    fake.on_create_topic = _hard_delete_mid_create
    provisioner = ManagedSnsProvisioner(fake, heartbeat=_beat)

    assert await provisioner.provision_source(source.id) is ProvisionOutcome.SKIPPED
    # Attempt A immediately deleted the just-created topic so no orphan remains.
    assert fake.topics == {}
    assert [c[0] for c in fake.calls] == ["CreateTopic", "DeleteTopic"]
    # Heartbeat ran before both AWS calls.
    assert heartbeats >= 2

    # Happy-path provisioning also heartbeats between every AWS call.
    source2 = await service.create_event_source(
        EventSourceCreate(name="Heartbeat check", config=_managed(bucket="hb-bucket"))
    )
    fake.on_create_topic = None
    heartbeats = 0
    assert (
        await provisioner.provision_source(source2.id) is ProvisionOutcome.PROVISIONED
    )
    assert heartbeats >= 4


async def test_edit_ready_source_returns_retryable_unavailable_not_final_offline(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    """Editing an online READY source returns retryable 503 while PENDING with topic_arn set."""
    source = await service.create_event_source(
        EventSourceCreate(
            name="Online source",
            config=_managed(),
            status=TriggerStatus.ONLINE,
        )
    )
    fake = FakeManagedSnsClient()
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED

    updated = await service.update_event_source(
        source.id, EventSourceUpdate(config=_managed(bucket="edited-bucket"))
    )
    assert updated.provisioning_status == ProvisioningStatus.PENDING.value
    assert updated.config["topic_arn"] is not None

    pending_with_topic = IngestSource(
        id=updated.id,
        workspace_id=updated.workspace_id,
        organization_id=uuid.uuid4(),
        kind=EventSourceKind.AWS_SNS_MANAGED,
        status=TriggerStatus.ONLINE,
        provisioning_status=ProvisioningStatus.PENDING,
        pin_key="topic_arn",
        pin_value=updated.config["topic_arn"],
        config=updated.config,
    )
    with pytest.raises(IngestError) as exc_info:
        ingest_service.require_online(pending_with_topic)
    assert exc_info.value.code is IngestErrorCode.UNAVAILABLE

    # FAILED with an existing topic_arn also answers retryable UNAVAILABLE (503)
    # so a working topic does not silently drop events with a final 409.
    failed_with_topic = IngestSource(
        id=updated.id,
        workspace_id=updated.workspace_id,
        organization_id=uuid.uuid4(),
        kind=EventSourceKind.AWS_SNS_MANAGED,
        status=TriggerStatus.ONLINE,
        provisioning_status=ProvisioningStatus.FAILED,
        pin_key="topic_arn",
        pin_value=updated.config["topic_arn"],
        config=updated.config,
    )
    with pytest.raises(IngestError) as failed_exc:
        ingest_service.require_online(failed_with_topic)
    assert failed_exc.value.code is IngestErrorCode.UNAVAILABLE

    # Explicitly offline source still drops with final SOURCE_OFFLINE (409).
    offline_source = IngestSource(
        id=updated.id,
        workspace_id=updated.workspace_id,
        organization_id=uuid.uuid4(),
        kind=EventSourceKind.AWS_SNS_MANAGED,
        status=TriggerStatus.OFFLINE,
        provisioning_status=ProvisioningStatus.PENDING,
        pin_key="topic_arn",
        pin_value=updated.config["topic_arn"],
        config=updated.config,
    )
    with pytest.raises(IngestError) as offline_exc:
        ingest_service.require_online(offline_source)
    assert offline_exc.value.code is IngestErrorCode.SOURCE_OFFLINE


async def test_teardown_keeps_row_on_sts_region_disabled_opt_in_access_denied_and_flag_off(
    service: TriggersService,
    session: AsyncSession,
    managed_sns_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STS RegionDisabledException, SNS OptInRequired, AccessDenied, and flag-off all keep the deleting row."""
    # 1. RegionDisabledException from STS -> never drop the deleting row.
    s1 = await service.create_event_source(
        EventSourceCreate(name="STS RegionDisabled", config=_managed(bucket="b-sts-rd"))
    )
    await service.delete_event_source(s1.id)
    fake = FakeManagedSnsClient()
    fake.fail_next["GetCallerIdentity"] = ManagedSnsClientError(
        action="GetCallerIdentity", code="RegionDisabledException", retryable=False
    )
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.teardown_source(s1.id) is TeardownOutcome.RETRYING
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == s1.id))
        )
        is not None
    )

    # 2. OptInRequired from SNS -> cannot distinguish account-level from region-level,
    # so keep the deleting row for retry instead of risking an orphan topic.
    s2 = await service.create_event_source(
        EventSourceCreate(name="OptIn SNS", config=_managed(bucket="b-optin-sns"))
    )
    assert await provisioner.provision_source(s2.id) is ProvisionOutcome.PROVISIONED
    await service.delete_event_source(s2.id)
    fake.fail_next["ListSubscriptionsByTopic"] = ManagedSnsClientError(
        action="ListSubscriptionsByTopic", code="OptInRequired", retryable=False
    )
    assert await provisioner.teardown_source(s2.id) is TeardownOutcome.RETRYING
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == s2.id))
        )
        is not None
    )

    # 3. AccessDenied -> row MUST remain in deleting for retry.
    s3 = await service.create_event_source(
        EventSourceCreate(name="AccessDenied", config=_managed(bucket="b-denied"))
    )
    assert await provisioner.provision_source(s3.id) is ProvisionOutcome.PROVISIONED
    await service.delete_event_source(s3.id)
    fake.fail_next["ListSubscriptionsByTopic"] = ManagedSnsClientError(
        action="ListSubscriptionsByTopic", code="AccessDenied", retryable=False
    )
    assert await provisioner.teardown_source(s3.id) is TeardownOutcome.RETRYING
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == s3.id))
        )
        is not None
    )

    # 4. Feature flag off -> reconciler activity is a no-op and keeps deleting row.
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_ENABLED", False)
    summary = await reconcile_managed_sns_batch(
        ReconcileBatchRequest(include_periodic=True)
    )
    assert summary.total_handled == 0
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == s3.id))
        )
        is not None
    )


async def test_teardown_conditional_delete_retries_when_concurrent_create_persists_topic_arn(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    """If attempt A persists a newly created topic_arn onto a deleting row before attempt B's
    final DELETE commits, B's conditional DELETE misses and the next pass cleans up the topic."""
    source = await service.create_event_source(
        EventSourceCreate(name="Teardown CAS race", config=_managed())
    )
    await service.delete_event_source(source.id)
    assert source.config.get("topic_arn") is None

    fake = FakeManagedSnsClient()
    provisioner = ManagedSnsProvisioner(fake, missing_delete_delay_seconds=0)

    async def _stale_create_lands_before_final_delete(_deleted_arn: str) -> None:
        # Simulate stale attempt A creating the topic and calling _persist_topic_arn
        # on the deleting row right before attempt B executes its final SQL DELETE.
        fake.on_delete_topic = None
        recreated_arn = await fake.create_topic(
            region="us-east-1",
            name=managed_topic_name(source.id),
            tags=managed_topic_tags(
                source_id=source.id, workspace_id=source.workspace_id
            ),
        )
        persist_state = await provisioner._persist_topic_arn(
            source_id=source.id,
            workspace_id=source.workspace_id,
            topic_arn=recreated_arn,
        )
        assert persist_state == "deleting"

    fake.on_delete_topic = _stale_create_lands_before_final_delete

    # Attempt B's conditional DELETE (config->>'topic_arn' IS NULL) misses because
    # attempt A persisted topic_arn onto the deleting row.
    assert await provisioner.teardown_source(source.id) is TeardownOutcome.SKIPPED
    row = await session.scalar(
        with_deleted(select(EventSource).where(EventSource.id == source.id))
    )
    assert row is not None
    assert row.provisioning_status == ProvisioningStatus.DELETING.value
    assert row.config["topic_arn"] in fake.topics

    # Next teardown pass loads the persisted topic_arn, deletes the topic, and removes the row.
    assert await provisioner.teardown_source(source.id) is TeardownOutcome.TORN_DOWN
    assert fake.topics == {}
    assert (
        await session.scalar(
            with_deleted(select(EventSource).where(EventSource.id == source.id))
        )
        is None
    )


async def test_overlapping_provision_retries_transient_delete_topic_when_row_missing(
    service: TriggersService, session: AsyncSession, managed_sns_enabled: None
) -> None:
    """Transient DeleteTopic failure on the 'missing' row path retries and cleans up the topic."""
    source = await service.create_event_source(
        EventSourceCreate(name="Missing delete retry", config=_managed())
    )
    fake = FakeManagedSnsClient()

    async def _hard_delete_mid_create(_arn: str) -> None:
        await session.execute(delete(EventSource).where(EventSource.id == source.id))
        await session.commit()
        fake.fail_next["DeleteTopic"] = ManagedSnsClientError(
            action="DeleteTopic", code="ServiceUnavailable", retryable=True
        )

    fake.on_create_topic = _hard_delete_mid_create
    provisioner = ManagedSnsProvisioner(fake, missing_delete_delay_seconds=0)

    assert await provisioner.provision_source(source.id) is ProvisionOutcome.SKIPPED
    assert fake.topics == {}
    assert len([c for c in fake.calls if c[0] == "DeleteTopic"]) == 2


async def test_throttling_stops_batch_early_and_skips_periodic_converge(
    service: TriggersService,
    managed_sns_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AWS throttling stops the work batch immediately and skips periodic convergence."""
    for idx in range(3):
        await service.create_event_source(
            EventSourceCreate(
                name=f"Throttle-{idx}", config=_managed(bucket=f"throttle-b-{idx}")
            )
        )

    fake = FakeManagedSnsClient()
    fake.fail_next["CreateTopic"] = ManagedSnsClientError(
        action="CreateTopic", code="Throttling", retryable=True
    )
    provisioner = ManagedSnsProvisioner(fake)

    summary = await provisioner.reconcile_work_batch()
    assert summary.throttled is True
    assert summary.retrying == 1
    assert summary.provisioned == 0
    # Stopped after the first throttled source instead of hammering AWS for all 3.
    assert len([c for c in fake.calls if c[0] == "CreateTopic"]) == 1

    # Also verify reconcile_managed_sns_batch skips reconcile_converge_batch when throttled.
    converge_called = False

    class _ThrottlingProvisioner(ManagedSnsProvisioner):
        async def reconcile_work_batch(self) -> Any:
            return summary

        async def reconcile_converge_batch(self, *, ready_after_id: Any = None) -> Any:
            nonlocal converge_called
            converge_called = True
            return summary

    monkeypatch.setattr(
        managed_sns_reconciler, "ManagedSnsProvisioner", _ThrottlingProvisioner
    )
    activity_summary = await reconcile_managed_sns_batch(
        ReconcileBatchRequest(include_periodic=True)
    )
    assert activity_summary.throttled is True
    assert converge_called is False


async def test_two_concurrent_sessions_at_workspace_cap_allow_only_one(
    managed_sns_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two real concurrent DB sessions racing at cap=1 allow exactly one managed source."""
    monkeypatch.setattr(config, "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", 1)
    engine = get_async_engine()
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    org = Organization(
        id=org_id,
        name=f"CapRace-{uuid.uuid4().hex[:8]}",
        slug=f"cap-{uuid.uuid4().hex[:8]}",
    )
    ws = Workspace(id=ws_id, name="cap-ws", organization_id=org_id)
    async with AsyncSession(engine, expire_on_commit=False) as setup_sess:
        setup_sess.add(org)
        setup_sess.add(ws)
        await setup_sess.commit()

    role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=org.id,
        workspace_id=ws.id,
        scopes=ADMIN_SCOPES,
    )
    barrier = asyncio.Event()
    entered = 0

    async def _create_one(idx: int) -> str:
        nonlocal entered
        async with AsyncSession(engine, expire_on_commit=False) as sess:
            svc = TriggersService(sess, role)
            entered += 1
            if entered == 2:
                barrier.set()
            await barrier.wait()
            try:
                await svc.create_event_source(
                    EventSourceCreate(
                        name=f"Race-{idx}", config=_managed(bucket=f"race-b-{idx}")
                    )
                )
                return "created"
            except TriggerError as exc:
                assert exc.code is TriggerErrorCode.CONFLICT
                return "conflict"

    try:
        results = await asyncio.gather(_create_one(1), _create_one(2))
        assert sorted(results) == ["conflict", "created"]
    finally:
        async with AsyncSession(engine, expire_on_commit=False) as cleanup_sess:
            await cleanup_sess.execute(
                delete(EventSource).where(EventSource.workspace_id == ws.id)
            )
            await cleanup_sess.execute(delete(Workspace).where(Workspace.id == ws.id))
            await cleanup_sess.execute(
                delete(Organization).where(Organization.id == org.id)
            )
            await cleanup_sess.commit()


async def test_is_managed_topic_arn_rejects_mismatched_region_or_partition() -> None:
    source_id = uuid.uuid4()
    name = managed_topic_name(source_id, prefix=TOPIC_PREFIX)
    assert is_managed_topic_arn(
        f"arn:aws:sns:us-east-1:{PLATFORM_ACCOUNT}:{name}",
        source_id=source_id,
        region="us-east-1",
        prefix=TOPIC_PREFIX,
    )
    assert not is_managed_topic_arn(
        f"arn:aws:sns:eu-west-1:{PLATFORM_ACCOUNT}:{name}",
        source_id=source_id,
        region="us-east-1",
        prefix=TOPIC_PREFIX,
    )
    assert not is_managed_topic_arn(
        f"arn:aws-cn:sns:us-east-1:{PLATFORM_ACCOUNT}:{name}",
        source_id=source_id,
        region="us-east-1",
        prefix=TOPIC_PREFIX,
    )


async def test_provision_retry_does_not_resubscribe_when_pending_subscription_exists(
    service: TriggersService, managed_sns_enabled: None
) -> None:
    """Provisioning retries wait for an existing PendingConfirmation subscription instead of re-calling Subscribe."""
    source = await service.create_event_source(
        EventSourceCreate(name="Pending sub reuse", config=_managed())
    )
    fake = FakeManagedSnsClient()
    provisioner = ManagedSnsProvisioner(fake)
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    assert len([c for c in fake.calls if c[0] == "Subscribe"]) == 1

    # Re-running provision_source while subscription is still PendingConfirmation
    # must NOT call Subscribe a second time.
    assert await provisioner.provision_source(source.id) is ProvisionOutcome.PROVISIONED
    assert len([c for c in fake.calls if c[0] == "Subscribe"]) == 1


async def test_ready_batch_throttled_preserves_partial_cursor(
    service: TriggersService, managed_sns_enabled: None
) -> None:
    """Throttling mid-page in reconcile_converge_batch preserves the last completed ready cursor."""
    fake = FakeManagedSnsClient()
    provisioner = ManagedSnsProvisioner(fake, converge_batch_size=5)
    ids: list[uuid.UUID] = []
    for idx in range(3):
        src = await service.create_event_source(
            EventSourceCreate(
                name=f"ReadyThrottle-{idx}", config=_managed(bucket=f"rt-b-{idx}")
            )
        )
        assert (
            await provisioner.provision_source(src.id) is ProvisionOutcome.PROVISIONED
        )
        ids.append(src.id)
    sorted_ids = sorted(ids)

    # Succeed on the first ready source, throttle with AWS's 'Throttled' code on the second.
    real_get_attrs = fake.get_topic_attributes
    seen = 0

    async def _throttle_second(*, region: str, topic_arn: str) -> Any:
        nonlocal seen
        seen += 1
        if seen == 2:
            raise ManagedSnsClientError(
                action="GetTopicAttributes", code="Throttled", retryable=True
            )
        return await real_get_attrs(region=region, topic_arn=topic_arn)

    fake.get_topic_attributes = _throttle_second  # type: ignore[method-assign]
    summary = await provisioner.reconcile_converge_batch()
    assert summary.throttled is True
    assert summary.next_ready_cursor == str(sorted_ids[0])
    assert seen == 2
