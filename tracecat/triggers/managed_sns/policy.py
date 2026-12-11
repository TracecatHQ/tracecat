"""Deterministic naming, topic policy, and user-facing errors for managed SNS."""

from __future__ import annotations

import uuid
from typing import Any

import orjson

from tracecat import config
from tracecat.logger.redaction import redact_url_secrets
from tracecat.triggers.ingest.aws_sns.types import SnsTopic
from tracecat.triggers.managed_sns.client import (
    ManagedSnsClientError,
    ManagedSnsErrorCode,
)
from tracecat.triggers.schemas import aws_partition_for_region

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


def managed_topic_name(source_id: uuid.UUID) -> str:
    """Return the deterministic SNS topic name for ``source_id``."""
    return f"{config.TRACECAT__MANAGED_SNS_TOPIC_PREFIX}{source_id.hex}"


def managed_topic_tags(
    *, source_id: uuid.UUID, workspace_id: uuid.UUID
) -> tuple[tuple[str, str], ...]:
    """Tags set on every managed topic so operators can identify it."""
    return (
        ("tracecat:managed", "true"),
        ("tracecat:source_id", str(source_id)),
        ("tracecat:workspace_id", str(workspace_id)),
    )


def is_managed_topic_arn(topic_arn: str, *, source_id: uuid.UUID, region: str) -> bool:
    """Whether ``topic_arn`` is exactly the managed topic of ``source_id`` in ``region``."""
    try:
        topic = SnsTopic.parse(topic_arn)
    except ValueError:
        return False
    region = region.strip().lower()
    return (
        topic.name == managed_topic_name(source_id)
        and topic.region == region
        and topic.partition == aws_partition_for_region(region)
    )


def build_managed_topic_policy(
    *, topic_arn: str, bucket: str, aws_account_id: str, partition: str
) -> dict[str, Any]:
    """Build the topic access policy: only ``bucket`` in ``aws_account_id`` may publish.

    Restricts ``sns:Publish`` to ``s3.amazonaws.com`` with both
    ``aws:SourceArn`` (exact bucket ARN via ``ArnEquals``) and
    ``aws:SourceAccount`` (exact 12-digit customer account ID).
    """
    # Untyped dict: this is the IAM policy document, serialized as-is.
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
                    "ArnEquals": {"aws:SourceArn": f"arn:{partition}:s3:::{bucket}"},
                    "StringEquals": {"aws:SourceAccount": aws_account_id},
                },
            }
        ],
    }


_PERMISSION_CODES = frozenset(
    {
        ManagedSnsErrorCode.ACCESS_DENIED,
        ManagedSnsErrorCode.ACCESS_DENIED_EXCEPTION,
        ManagedSnsErrorCode.AUTHORIZATION_ERROR,
        ManagedSnsErrorCode.AUTHORIZATION_ERROR_EXCEPTION,
        ManagedSnsErrorCode.INVALID_CLIENT_TOKEN_ID,
        ManagedSnsErrorCode.UNRECOGNIZED_CLIENT_EXCEPTION,
    }
)
_INVALID_PARAMETER_CODES = frozenset(
    {
        ManagedSnsErrorCode.INVALID_PARAMETER,
        ManagedSnsErrorCode.INVALID_PARAMETER_EXCEPTION,
        ManagedSnsErrorCode.INVALID_PARAMETER_VALUE,
    }
)


def format_provisioning_error(exc: ManagedSnsClientError, *, region: str) -> str:
    """Turn a structured SNS client error into a safe, user-actionable message."""
    code = exc.code
    if code == ManagedSnsErrorCode.OPT_IN_REQUIRED:
        message = (
            f"AWS region {region} is not enabled on this deployment's AWS account."
            f" Ask your Tracecat administrator to enable {region} or choose"
            " another allowed region."
        )
    elif code in _PERMISSION_CODES:
        message = (
            "Tracecat does not have AWS IAM permission to manage SNS topics."
            " Ask your Tracecat administrator to verify the background worker"
            " IAM role and credentials."
        )
    elif code == ManagedSnsErrorCode.TOPIC_LIMIT_EXCEEDED:
        message = (
            f"AWS SNS topic quota reached in region {region}. Delete unused"
            " event sources or ask your administrator to raise the SNS topic"
            " limit."
        )
    elif code == ManagedSnsErrorCode.SUBSCRIPTION_LIMIT_EXCEEDED:
        message = (
            f"AWS SNS subscription quota reached in region {region}. Ask your"
            " administrator to raise the SNS subscription limit."
        )
    elif code in _INVALID_PARAMETER_CODES:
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
