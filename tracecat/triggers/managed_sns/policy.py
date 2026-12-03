"""Pure domain types, deterministic naming, topic policies, and error formatting for managed SNS."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import orjson

from tracecat import config
from tracecat.logger.redaction import redact_url_secrets
from tracecat.triggers.ingest.aws_sns.types import SnsTopic
from tracecat.triggers.managed_sns.client import ManagedSnsClientError

TOPIC_ARN_KEY = "topic_arn"

# ~1 hour HTTPS retry policy with exponential backoff and no DLQ (decision 2).
MANAGED_SNS_DELIVERY_POLICY: str = orjson.dumps(
    {
        "healthyRetryPolicy": {
            "minDelayTarget": 5,
            "maxDelayTarget": 60,
            "numRetries": 60,
            "numMaxDelayRetries": 50,
            "numNoDelayRetries": 3,
            "numMinDelayRetries": 2,
            "backoffFunction": "exponential",
        }
    },
    option=orjson.OPT_SORT_KEYS,
).decode()

_MANAGED_TAG_KEY = "tracecat:managed"
_SOURCE_ID_TAG_KEY = "tracecat:source_id"
_WORKSPACE_ID_TAG_KEY = "tracecat:workspace_id"


class ProvisionOutcome(StrEnum):
    """Result of provisioning one managed SNS event source."""

    PROVISIONED = "provisioned"
    RETRYING = "retrying"
    FAILED = "failed"
    SKIPPED = "skipped"


class TeardownOutcome(StrEnum):
    """Result of tearing down one deleting managed SNS event source."""

    TORN_DOWN = "torn_down"
    RETRYING = "retrying"
    SKIPPED = "skipped"


class ReconcileReadyOutcome(StrEnum):
    """Result of reconciling one ready managed SNS event source."""

    OK = "ok"
    REPAIRED = "repaired"
    FAILED = "failed"
    RETRYING = "retrying"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class ManagedSnsReconcileSummary:
    """Counts produced by one managed SNS reconciliation run."""

    provisioned: int = 0
    failed: int = 0
    retrying: int = 0
    torn_down: int = 0
    repaired: int = 0
    skipped: int = 0
    next_ready_cursor: str | None = None
    throttled: bool = False

    @property
    def total_handled(self) -> int:
        return (
            self.provisioned
            + self.failed
            + self.retrying
            + self.torn_down
            + self.repaired
            + self.skipped
        )

    def merged(self, other: ManagedSnsReconcileSummary) -> ManagedSnsReconcileSummary:
        return ManagedSnsReconcileSummary(
            provisioned=self.provisioned + other.provisioned,
            failed=self.failed + other.failed,
            retrying=self.retrying + other.retrying,
            torn_down=self.torn_down + other.torn_down,
            repaired=self.repaired + other.repaired,
            skipped=self.skipped + other.skipped,
            next_ready_cursor=(
                other.next_ready_cursor
                if other.next_ready_cursor is not None
                else self.next_ready_cursor
            ),
            throttled=self.throttled or other.throttled,
        )


def managed_topic_name(source_id: uuid.UUID, *, prefix: str | None = None) -> str:
    """Return the deterministic SNS topic name for ``source_id``."""
    effective_prefix = (
        config.TRACECAT__MANAGED_SNS_TOPIC_PREFIX if prefix is None else prefix
    )
    return f"{effective_prefix}{source_id.hex}"


def managed_topic_tags(
    *, source_id: uuid.UUID, workspace_id: uuid.UUID
) -> tuple[tuple[str, str], ...]:
    """Return deterministic tags attached to every managed SNS topic on create."""
    return (
        (_MANAGED_TAG_KEY, "true"),
        (_SOURCE_ID_TAG_KEY, str(source_id)),
        (_WORKSPACE_ID_TAG_KEY, str(workspace_id)),
    )


def aws_partition_for_region(region: str) -> str:
    """Return the AWS partition (`aws`, `aws-cn`, or `aws-us-gov`) for ``region``."""
    normalized = region.strip().lower()
    if normalized.startswith("cn-"):
        return "aws-cn"
    if normalized.startswith("us-gov-"):
        return "aws-us-gov"
    return "aws"


def is_managed_topic_arn(
    topic_arn: str,
    *,
    source_id: uuid.UUID | None = None,
    region: str | None = None,
    prefix: str | None = None,
) -> bool:
    """Check that ``topic_arn`` is a valid SNS topic under the managed prefix.

    When ``source_id`` is provided, requires the topic name to match the exact
    deterministic name for that source. When ``region`` is provided, also
    requires the ARN's region and AWS partition to match ``region``.
    """
    try:
        topic = SnsTopic.parse(topic_arn)
    except ValueError:
        return False
    effective_prefix = (
        config.TRACECAT__MANAGED_SNS_TOPIC_PREFIX if prefix is None else prefix
    )
    if not topic.name.startswith(effective_prefix):
        return False
    if region is not None:
        normalized_region = region.strip().lower()
        if (
            topic.region != normalized_region
            or topic.partition != aws_partition_for_region(normalized_region)
        ):
            return False
    if source_id is not None:
        return topic.name == managed_topic_name(source_id, prefix=effective_prefix)
    return True


def build_managed_topic_policy(
    *,
    topic_arn: str,
    bucket: str,
    aws_account_id: str,
    partition: str = "aws",
) -> dict[str, Any]:
    """Build the S3-only SNS topic access policy for one managed source.

    Restricts ``sns:Publish`` to ``s3.amazonaws.com`` with both
    ``aws:SourceArn`` (exact bucket ARN via ``ArnEquals``) and
    ``aws:SourceAccount`` (exact 12-digit customer account ID).
    """
    return {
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
                    "ArnEquals": {
                        "aws:SourceArn": f"arn:{partition}:s3:::{bucket}",
                    },
                    "StringEquals": {
                        "aws:SourceAccount": aws_account_id,
                    },
                },
            }
        ],
    }


def serialize_managed_topic_policy(
    *,
    topic_arn: str,
    bucket: str,
    aws_account_id: str,
    partition: str = "aws",
) -> str:
    """Serialize ``build_managed_topic_policy`` as canonical JSON."""
    return orjson.dumps(
        build_managed_topic_policy(
            topic_arn=topic_arn,
            bucket=bucket,
            aws_account_id=aws_account_id,
            partition=partition,
        ),
        option=orjson.OPT_SORT_KEYS,
    ).decode()


def policies_match(
    actual_policy_json: str | None, expected_policy: dict[str, Any]
) -> bool:
    """Return whether a topic's stored Policy JSON equals ``expected_policy``."""
    if not actual_policy_json:
        return False
    try:
        actual = orjson.loads(actual_policy_json)
    except orjson.JSONDecodeError:
        return False
    return isinstance(actual, dict) and actual == expected_policy


def format_provisioning_error(exc: ManagedSnsClientError, *, region: str) -> str:
    """Turn a structured SNS client error into a safe, user-actionable message."""
    code = exc.code
    if code == "OptInRequired":
        message = (
            f"AWS region {region} is not enabled on this deployment's AWS account."
            f" Ask your Tracecat administrator to enable {region} or choose"
            " another allowed region."
        )
    elif code in {
        "AccessDenied",
        "AccessDeniedException",
        "AuthorizationError",
        "AuthorizationErrorException",
        "InvalidClientTokenId",
        "UnrecognizedClientException",
    }:
        message = (
            "Tracecat does not have AWS IAM permission to manage SNS topics."
            " Ask your Tracecat administrator to verify the background worker"
            " IAM role and credentials."
        )
    elif code == "TopicLimitExceeded":
        message = (
            f"AWS SNS topic quota reached in region {region}. Delete unused"
            " event sources or ask your administrator to raise the SNS topic"
            " limit."
        )
    elif code == "SubscriptionLimitExceeded":
        message = (
            f"AWS SNS subscription quota reached in region {region}. Ask your"
            " administrator to raise the SNS subscription limit."
        )
    elif code in {
        "InvalidParameter",
        "InvalidParameterException",
        "InvalidParameterValue",
    }:
        message = (
            "AWS SNS rejected the topic or subscription configuration. Check"
            " the bucket, AWS account ID, and region, or contact your Tracecat"
            " administrator."
        )
    elif exc.retryable:
        message = (
            f"Temporary AWS SNS error during {exc.action} ({code})."
            " Tracecat will retry automatically."
        )
    else:
        message = (
            f"AWS SNS {exc.action} failed ({code}). Retry or contact your"
            " Tracecat administrator."
        )
    return redact_url_secrets(message)
