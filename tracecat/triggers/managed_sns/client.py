"""Thin SNS client wrapper scoped to the merged managed-SNS worker IAM contract.

The background worker role is granted only these eight SNS actions on
``arn:<partition>:sns:<region-or-*>:<account>:<prefix>*``:

- ``sns:CreateTopic`` + ``sns:TagResource`` (via ``create_topic``)
- ``sns:GetTopicAttributes`` (via ``get_topic_attributes``)
- ``sns:SetTopicAttributes`` (via ``set_topic_attributes``)
- ``sns:ListSubscriptionsByTopic`` (via ``list_subscriptions_by_topic``)
- ``sns:Subscribe`` (via ``subscribe``, HTTPS only)
- ``sns:Unsubscribe`` (via ``unsubscribe``)
- ``sns:DeleteTopic`` (via ``delete_topic``)

Account-wide list actions (``sns:ListTopics``, ``sns:ListSubscriptions``) and
``sns:ListTagsForResource`` are intentionally absent from the IAM contract and
are never called here. ``sts:GetCallerIdentity`` (used only as a teardown
fallback when a deleting row has no persisted ``topic_arn`` yet) requires no
IAM permissions in AWS.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import aioboto3
from aiobotocore.config import AioConfig
from botocore.exceptions import BotoCoreError, ClientError

from tracecat.exceptions import TracecatException

# AWS SNS ClientError codes where retrying without a config/IAM change cannot
# succeed. Everything else (throttling, 5xx, transport errors) is retryable.
_PERMANENT_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "AuthorizationError",
        "AuthorizationErrorException",
        "EndpointDisabled",
        "InvalidClientTokenId",
        "InvalidParameter",
        "InvalidParameterException",
        "InvalidParameterValue",
        "InvalidSecurity",
        "OptInRequired",
        "RegionDisabledException",
        "SubscriptionLimitExceeded",
        "TopicLimitExceeded",
        "UnrecognizedClientException",
    }
)
_NOT_FOUND_CODES = frozenset({"NotFound", "NotFoundException"})
THROTTLING_ERROR_CODES = frozenset(
    {
        "Throttled",
        "Throttling",
        "ThrottlingException",
        "TooManyRequestsException",
        "RequestLimitExceeded",
    }
)

_WORKER_SNS_CLIENT_CONFIG = AioConfig(
    connect_timeout=5,
    read_timeout=15,
    retries={"max_attempts": 2, "mode": "standard"},
)


@dataclass(frozen=True, slots=True)
class SnsSubscription:
    """One SNS subscription returned by ``ListSubscriptionsByTopic``."""

    subscription_arn: str
    protocol: str
    endpoint: str


@dataclass(frozen=True, slots=True)
class SnsTopicAttributes:
    """Topic attributes read by reconciliation."""

    policy: str | None


class ManagedSnsClientError(TracecatException):
    """Structured SNS API error without secret URLs or raw AWS error text."""

    def __init__(self, *, action: str, code: str, retryable: bool) -> None:
        super().__init__(f"SNS {action} failed ({code})")
        self.action = action
        self.code = code
        self.retryable = retryable

    @property
    def is_throttling(self) -> bool:
        """Whether this error indicates AWS API throttling."""
        return self.code in THROTTLING_ERROR_CODES


class ManagedSnsClient(Protocol):
    """Per-topic SNS operations used by the managed SNS provisioner/reconciler."""

    async def create_topic(
        self, *, region: str, name: str, tags: Sequence[tuple[str, str]]
    ) -> str:
        """Create or fetch a Standard SNS topic with ``name`` and ``tags``."""
        ...

    async def get_topic_attributes(
        self, *, region: str, topic_arn: str
    ) -> SnsTopicAttributes | None:
        """Return topic attributes, or ``None`` if the topic does not exist."""
        ...

    async def set_topic_attributes(
        self,
        *,
        region: str,
        topic_arn: str,
        attribute_name: str,
        attribute_value: str,
    ) -> None:
        """Set one attribute on an existing SNS topic."""
        ...

    async def list_subscriptions_by_topic(
        self, *, region: str, topic_arn: str
    ) -> list[SnsSubscription] | None:
        """Return all subscriptions on ``topic_arn``, or ``None`` if missing."""
        ...

    async def subscribe(
        self,
        *,
        region: str,
        topic_arn: str,
        endpoint: str,
        delivery_policy: str,
    ) -> str:
        """Subscribe ``endpoint`` over HTTPS with ``delivery_policy``."""
        ...

    async def unsubscribe(self, *, region: str, subscription_arn: str) -> None:
        """Remove a subscription, treating ``NotFound`` as already removed."""
        ...

    async def delete_topic(self, *, region: str, topic_arn: str) -> None:
        """Delete a topic, treating ``NotFound`` as already deleted."""
        ...

    async def get_caller_identity(
        self, *, fallback_region: str | None = None
    ) -> tuple[str, str]:
        """Return ``(partition, account_id)`` for the worker's AWS identity.

        Calls ``sts:GetCallerIdentity`` in the worker's own region, falling
        back to ``fallback_region`` if the worker session has no region set,
        and failing with a retryable error if neither is set.
        """
        ...


def _client_error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code") or "Unknown")


def _wrap_client_error(action: str, exc: ClientError) -> ManagedSnsClientError:
    code = _client_error_code(exc)
    retryable = code not in _PERMANENT_ERROR_CODES and code not in _NOT_FOUND_CODES
    return ManagedSnsClientError(action=action, code=code, retryable=retryable)


def _wrap_botocore_error(action: str, exc: BotoCoreError) -> ManagedSnsClientError:
    return ManagedSnsClientError(action=action, code=type(exc).__name__, retryable=True)


class Aioboto3ManagedSnsClient:
    """``ManagedSnsClient`` backed by ``aioboto3`` using the worker's IAM role."""

    def __init__(self, session: aioboto3.Session | None = None) -> None:
        self._session = session or aioboto3.Session()

    async def create_topic(
        self, *, region: str, name: str, tags: Sequence[tuple[str, str]]
    ) -> str:
        try:
            async with self._session.client(
                "sns", region_name=region, config=_WORKER_SNS_CLIENT_CONFIG
            ) as sns:
                response = await sns.create_topic(
                    Name=name,
                    Tags=[{"Key": key, "Value": value} for key, value in tags],
                )
        except ClientError as exc:
            raise _wrap_client_error("CreateTopic", exc) from None
        except BotoCoreError as exc:
            raise _wrap_botocore_error("CreateTopic", exc) from None
        return str(response["TopicArn"])

    async def get_topic_attributes(
        self, *, region: str, topic_arn: str
    ) -> SnsTopicAttributes | None:
        try:
            async with self._session.client(
                "sns", region_name=region, config=_WORKER_SNS_CLIENT_CONFIG
            ) as sns:
                response = await sns.get_topic_attributes(TopicArn=topic_arn)
        except ClientError as exc:
            if _client_error_code(exc) in _NOT_FOUND_CODES:
                return None
            raise _wrap_client_error("GetTopicAttributes", exc) from None
        except BotoCoreError as exc:
            raise _wrap_botocore_error("GetTopicAttributes", exc) from None
        attributes = response.get("Attributes") or {}
        raw_policy = attributes.get("Policy")
        return SnsTopicAttributes(
            policy=raw_policy if isinstance(raw_policy, str) else None
        )

    async def set_topic_attributes(
        self,
        *,
        region: str,
        topic_arn: str,
        attribute_name: str,
        attribute_value: str,
    ) -> None:
        try:
            async with self._session.client(
                "sns", region_name=region, config=_WORKER_SNS_CLIENT_CONFIG
            ) as sns:
                await sns.set_topic_attributes(
                    TopicArn=topic_arn,
                    AttributeName=attribute_name,
                    AttributeValue=attribute_value,
                )
        except ClientError as exc:
            raise _wrap_client_error("SetTopicAttributes", exc) from None
        except BotoCoreError as exc:
            raise _wrap_botocore_error("SetTopicAttributes", exc) from None

    async def list_subscriptions_by_topic(
        self, *, region: str, topic_arn: str
    ) -> list[SnsSubscription] | None:
        subscriptions: list[SnsSubscription] = []
        next_token: str | None = None
        try:
            async with self._session.client(
                "sns", region_name=region, config=_WORKER_SNS_CLIENT_CONFIG
            ) as sns:
                while True:
                    if next_token is None:
                        response = await sns.list_subscriptions_by_topic(
                            TopicArn=topic_arn
                        )
                    else:
                        response = await sns.list_subscriptions_by_topic(
                            TopicArn=topic_arn, NextToken=next_token
                        )
                    for item in response.get("Subscriptions") or ():
                        subscriptions.append(
                            SnsSubscription(
                                subscription_arn=str(item.get("SubscriptionArn") or ""),
                                protocol=str(item.get("Protocol") or ""),
                                endpoint=str(item.get("Endpoint") or ""),
                            )
                        )
                    token = response.get("NextToken")
                    if not token:
                        break
                    next_token = str(token)
        except ClientError as exc:
            if _client_error_code(exc) in _NOT_FOUND_CODES:
                return None
            raise _wrap_client_error("ListSubscriptionsByTopic", exc) from None
        except BotoCoreError as exc:
            raise _wrap_botocore_error("ListSubscriptionsByTopic", exc) from None
        return subscriptions

    async def subscribe(
        self,
        *,
        region: str,
        topic_arn: str,
        endpoint: str,
        delivery_policy: str,
    ) -> str:
        try:
            async with self._session.client(
                "sns", region_name=region, config=_WORKER_SNS_CLIENT_CONFIG
            ) as sns:
                response = await sns.subscribe(
                    TopicArn=topic_arn,
                    Protocol="https",
                    Endpoint=endpoint,
                    Attributes={"DeliveryPolicy": delivery_policy},
                    ReturnSubscriptionArn=True,
                )
        except ClientError as exc:
            raise _wrap_client_error("Subscribe", exc) from None
        except BotoCoreError as exc:
            raise _wrap_botocore_error("Subscribe", exc) from None
        return str(response.get("SubscriptionArn") or "")

    async def unsubscribe(self, *, region: str, subscription_arn: str) -> None:
        try:
            async with self._session.client(
                "sns", region_name=region, config=_WORKER_SNS_CLIENT_CONFIG
            ) as sns:
                await sns.unsubscribe(SubscriptionArn=subscription_arn)
        except ClientError as exc:
            if _client_error_code(exc) in _NOT_FOUND_CODES:
                return
            raise _wrap_client_error("Unsubscribe", exc) from None
        except BotoCoreError as exc:
            raise _wrap_botocore_error("Unsubscribe", exc) from None

    async def delete_topic(self, *, region: str, topic_arn: str) -> None:
        try:
            async with self._session.client(
                "sns", region_name=region, config=_WORKER_SNS_CLIENT_CONFIG
            ) as sns:
                await sns.delete_topic(TopicArn=topic_arn)
        except ClientError as exc:
            if _client_error_code(exc) in _NOT_FOUND_CODES:
                return
            raise _wrap_client_error("DeleteTopic", exc) from None
        except BotoCoreError as exc:
            raise _wrap_botocore_error("DeleteTopic", exc) from None

    async def get_caller_identity(
        self, *, fallback_region: str | None = None
    ) -> tuple[str, str]:
        # Prefer the worker's own AWS region so an un-opted-in source region
        # cannot break STS; fall back to the source's configured region (never
        # a hardcoded commercial region) if the worker has no region configured.
        sts_region = getattr(self._session, "region_name", None) or fallback_region
        if not sts_region:
            raise ManagedSnsClientError(
                action="GetCallerIdentity",
                code="MissingRegion",
                retryable=True,
            )
        try:
            async with self._session.client(
                "sts", region_name=sts_region, config=_WORKER_SNS_CLIENT_CONFIG
            ) as sts:
                response = await sts.get_caller_identity()
        except ClientError as exc:
            raise _wrap_client_error("GetCallerIdentity", exc) from None
        except BotoCoreError as exc:
            raise _wrap_botocore_error("GetCallerIdentity", exc) from None
        account_id = str(response.get("Account") or "")
        caller_arn = str(response.get("Arn") or "")
        parts = caller_arn.split(":")
        partition = parts[1] if len(parts) >= 2 and parts[1] else "aws"
        if not account_id:
            raise ManagedSnsClientError(
                action="GetCallerIdentity",
                code="InvalidResponse",
                retryable=True,
            )
        return (partition, account_id)
