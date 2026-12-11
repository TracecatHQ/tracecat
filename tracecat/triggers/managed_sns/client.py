"""Thin SNS client scoped to the managed-SNS background worker IAM grant.

The worker role may call only these SNS actions on
``arn:<partition>:sns:<region-or-*>:<account>:<prefix>*``: ``CreateTopic`` and
``TagResource`` (``create_topic``), ``SetTopicAttributes``,
``ListSubscriptionsByTopic``, ``Subscribe`` (HTTPS only), ``Unsubscribe`` and
``DeleteTopic``. ``GetTopicAttributes`` is granted but unused. Account-wide
list actions (``ListTopics``, ``ListSubscriptions``, ``ListTagsForResource``)
are not granted and never called. ``sts:GetCallerIdentity`` needs no IAM grant.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, Protocol

import aioboto3
from aiobotocore.config import AioConfig
from botocore.exceptions import BotoCoreError, ClientError

from tracecat.exceptions import TracecatException

type ManagedSnsAction = Literal[
    "CreateTopic",
    "SetTopicAttributes",
    "ListSubscriptionsByTopic",
    "Subscribe",
    "Unsubscribe",
    "DeleteTopic",
    "GetCallerIdentity",
]


class ManagedSnsErrorCode(StrEnum):
    """Known AWS SNS and STS error codes handled by managed SNS provisioning."""

    ACCESS_DENIED = "AccessDenied"
    ACCESS_DENIED_EXCEPTION = "AccessDeniedException"
    AUTHORIZATION_ERROR = "AuthorizationError"
    AUTHORIZATION_ERROR_EXCEPTION = "AuthorizationErrorException"
    ENDPOINT_DISABLED = "EndpointDisabled"
    INVALID_CLIENT_TOKEN_ID = "InvalidClientTokenId"
    INVALID_PARAMETER = "InvalidParameter"
    INVALID_PARAMETER_EXCEPTION = "InvalidParameterException"
    INVALID_PARAMETER_VALUE = "InvalidParameterValue"
    INVALID_RESPONSE = "InvalidResponse"
    INVALID_SECURITY = "InvalidSecurity"
    NOT_FOUND = "NotFound"
    NOT_FOUND_EXCEPTION = "NotFoundException"
    OPT_IN_REQUIRED = "OptInRequired"
    REGION_DISABLED_EXCEPTION = "RegionDisabledException"
    REQUEST_LIMIT_EXCEEDED = "RequestLimitExceeded"
    SUBSCRIPTION_LIMIT_EXCEEDED = "SubscriptionLimitExceeded"
    THROTTLED = "Throttled"
    THROTTLING = "Throttling"
    THROTTLING_EXCEPTION = "ThrottlingException"
    TOO_MANY_REQUESTS_EXCEPTION = "TooManyRequestsException"
    TOPIC_LIMIT_EXCEEDED = "TopicLimitExceeded"
    UNKNOWN = "Unknown"
    UNRECOGNIZED_CLIENT_EXCEPTION = "UnrecognizedClientException"


# Codes where a retry cannot succeed without a config or IAM change.
_PERMANENT_ERROR_CODES = frozenset(
    {
        ManagedSnsErrorCode.ACCESS_DENIED,
        ManagedSnsErrorCode.ACCESS_DENIED_EXCEPTION,
        ManagedSnsErrorCode.AUTHORIZATION_ERROR,
        ManagedSnsErrorCode.AUTHORIZATION_ERROR_EXCEPTION,
        ManagedSnsErrorCode.ENDPOINT_DISABLED,
        ManagedSnsErrorCode.INVALID_CLIENT_TOKEN_ID,
        ManagedSnsErrorCode.INVALID_PARAMETER,
        ManagedSnsErrorCode.INVALID_PARAMETER_EXCEPTION,
        ManagedSnsErrorCode.INVALID_PARAMETER_VALUE,
        ManagedSnsErrorCode.INVALID_SECURITY,
        ManagedSnsErrorCode.OPT_IN_REQUIRED,
        ManagedSnsErrorCode.REGION_DISABLED_EXCEPTION,
        ManagedSnsErrorCode.SUBSCRIPTION_LIMIT_EXCEEDED,
        ManagedSnsErrorCode.TOPIC_LIMIT_EXCEEDED,
        ManagedSnsErrorCode.UNRECOGNIZED_CLIENT_EXCEPTION,
    }
)
_NOT_FOUND_CODES = frozenset(
    {ManagedSnsErrorCode.NOT_FOUND, ManagedSnsErrorCode.NOT_FOUND_EXCEPTION}
)
_THROTTLING_CODES = frozenset(
    {
        ManagedSnsErrorCode.THROTTLED,
        ManagedSnsErrorCode.THROTTLING,
        ManagedSnsErrorCode.THROTTLING_EXCEPTION,
        ManagedSnsErrorCode.TOO_MANY_REQUESTS_EXCEPTION,
        ManagedSnsErrorCode.REQUEST_LIMIT_EXCEEDED,
    }
)

_CONNECT_TIMEOUT_SECONDS = 5
_READ_TIMEOUT_SECONDS = 15
_TOTAL_ATTEMPTS = 2  # The first try plus one retry.
# Longest one call can take, before the short retry backoff. The reconciler's
# heartbeat timeout must stay well above it.
MAX_CALL_SECONDS = _TOTAL_ATTEMPTS * (_CONNECT_TIMEOUT_SECONDS + _READ_TIMEOUT_SECONDS)
_CLIENT_CONFIG = AioConfig(
    connect_timeout=_CONNECT_TIMEOUT_SECONDS,
    read_timeout=_READ_TIMEOUT_SECONDS,
    # botocore's ``max_attempts`` counts retries only; ``total_max_attempts``
    # counts every try, which is what MAX_CALL_SECONDS assumes.
    retries={"total_max_attempts": _TOTAL_ATTEMPTS, "mode": "standard"},
)


@dataclass(frozen=True, slots=True)
class AwsCallerIdentity:
    """Worker AWS partition and account ID from ``sts:GetCallerIdentity``."""

    partition: str
    account_id: str


@dataclass(frozen=True, slots=True)
class SnsSubscription:
    """One SNS subscription returned by ``ListSubscriptionsByTopic``."""

    subscription_arn: str
    protocol: str
    endpoint: str

    @property
    def confirmed(self) -> bool:
        """Pending subscriptions report ``PendingConfirmation`` instead of an ARN."""
        return self.subscription_arn.startswith("arn:")


class ManagedSnsClientError(TracecatException):
    """Structured SNS API error without secret URLs or raw AWS error text."""

    def __init__(self, *, action: ManagedSnsAction, code: str, retryable: bool) -> None:
        super().__init__(f"SNS {action} failed ({code})")
        self.action = action
        self.code = code
        self.retryable = retryable

    @property
    def is_throttling(self) -> bool:
        return self.code in _THROTTLING_CODES

    @property
    def is_not_found(self) -> bool:
        return self.code in _NOT_FOUND_CODES


class ManagedSnsClient(Protocol):
    """Per-topic SNS operations used by the managed SNS provisioner."""

    async def create_topic(
        self, *, region: str, name: str, tags: Sequence[tuple[str, str]]
    ) -> str:
        """Create (or fetch, if it exists) a standard topic and return its ARN."""
        ...

    async def set_topic_policy(
        self, *, region: str, topic_arn: str, policy: str
    ) -> None:
        """Replace the topic's access policy. Raises a not-found error if missing."""
        ...

    async def list_subscriptions_by_topic(
        self, *, region: str, topic_arn: str
    ) -> list[SnsSubscription] | None:
        """Return every subscription on the topic, or ``None`` if it is missing."""
        ...

    async def subscribe(
        self, *, region: str, topic_arn: str, endpoint: str, delivery_policy: str
    ) -> None:
        """Subscribe ``endpoint`` over HTTPS; SNS then sends a confirmation."""
        ...

    async def unsubscribe(self, *, region: str, subscription_arn: str) -> None:
        """Remove a subscription; a missing one counts as removed."""
        ...

    async def delete_topic(self, *, region: str, topic_arn: str) -> None:
        """Delete a topic; a missing one counts as deleted."""
        ...

    async def get_caller_identity(self, *, fallback_region: str) -> AwsCallerIdentity:
        """Return the worker's AWS partition and account ID.

        Calls STS in the worker's own region, or in ``fallback_region`` when
        the worker has none configured.
        """
        ...


def _wrap_client_error(
    action: ManagedSnsAction, exc: ClientError
) -> ManagedSnsClientError:
    """Keep only the AWS error code: messages can echo the secret endpoint URL."""
    code = str(exc.response.get("Error", {}).get("Code") or ManagedSnsErrorCode.UNKNOWN)
    retryable = code not in _PERMANENT_ERROR_CODES and code not in _NOT_FOUND_CODES
    return ManagedSnsClientError(action=action, code=code, retryable=retryable)


class Aioboto3ManagedSnsClient:
    """``ManagedSnsClient`` backed by ``aioboto3`` using the worker's IAM role.

    ``heartbeat`` runs before every AWS call, so a Temporal activity stays
    alive however many calls one source needs.
    """

    def __init__(
        self,
        session: aioboto3.Session | None = None,
        *,
        heartbeat: Callable[[], None] = lambda: None,
    ) -> None:
        self._session = session or aioboto3.Session()
        self._heartbeat = heartbeat

    @asynccontextmanager
    async def _client(
        self,
        service: Literal["sns", "sts"],
        region: str,
        action: ManagedSnsAction,
    ) -> AsyncGenerator[Any]:
        # aiobotocore clients are dynamically typed, hence ``Any``.
        self._heartbeat()
        try:
            async with self._session.client(
                service, region_name=region, config=_CLIENT_CONFIG
            ) as client:
                yield client
        except ClientError as exc:
            raise _wrap_client_error(action, exc) from None
        except BotoCoreError as exc:
            raise ManagedSnsClientError(
                action=action, code=type(exc).__name__, retryable=True
            ) from None

    async def create_topic(
        self, *, region: str, name: str, tags: Sequence[tuple[str, str]]
    ) -> str:
        async with self._client("sns", region, "CreateTopic") as sns:
            response = await sns.create_topic(
                Name=name, Tags=[{"Key": key, "Value": value} for key, value in tags]
            )
        return str(response["TopicArn"])

    async def set_topic_policy(
        self, *, region: str, topic_arn: str, policy: str
    ) -> None:
        async with self._client("sns", region, "SetTopicAttributes") as sns:
            await sns.set_topic_attributes(
                TopicArn=topic_arn, AttributeName="Policy", AttributeValue=policy
            )

    async def list_subscriptions_by_topic(
        self, *, region: str, topic_arn: str
    ) -> list[SnsSubscription] | None:
        subscriptions: list[SnsSubscription] = []
        page_args = {"TopicArn": topic_arn}
        try:
            async with self._client("sns", region, "ListSubscriptionsByTopic") as sns:
                while True:
                    response = await sns.list_subscriptions_by_topic(**page_args)
                    subscriptions.extend(
                        SnsSubscription(
                            subscription_arn=str(item.get("SubscriptionArn") or ""),
                            protocol=str(item.get("Protocol") or ""),
                            endpoint=str(item.get("Endpoint") or ""),
                        )
                        for item in response.get("Subscriptions") or ()
                    )
                    if not (token := response.get("NextToken")):
                        return subscriptions
                    page_args["NextToken"] = str(token)
                    self._heartbeat()
        except ManagedSnsClientError as exc:
            if exc.is_not_found:
                return None
            raise

    async def subscribe(
        self, *, region: str, topic_arn: str, endpoint: str, delivery_policy: str
    ) -> None:
        async with self._client("sns", region, "Subscribe") as sns:
            await sns.subscribe(
                TopicArn=topic_arn,
                Protocol="https",
                Endpoint=endpoint,
                Attributes={"DeliveryPolicy": delivery_policy},
            )

    async def unsubscribe(self, *, region: str, subscription_arn: str) -> None:
        try:
            async with self._client("sns", region, "Unsubscribe") as sns:
                await sns.unsubscribe(SubscriptionArn=subscription_arn)
        except ManagedSnsClientError as exc:
            if not exc.is_not_found:
                raise

    async def delete_topic(self, *, region: str, topic_arn: str) -> None:
        try:
            async with self._client("sns", region, "DeleteTopic") as sns:
                await sns.delete_topic(TopicArn=topic_arn)
        except ManagedSnsClientError as exc:
            if not exc.is_not_found:
                raise

    async def get_caller_identity(self, *, fallback_region: str) -> AwsCallerIdentity:
        # The worker's own region first: STS may be off in an opt-in source region.
        region = self._session.region_name or fallback_region
        async with self._client("sts", region, "GetCallerIdentity") as sts:
            response = await sts.get_caller_identity()
        account_id = str(response.get("Account") or "")
        if not account_id:
            raise ManagedSnsClientError(
                action="GetCallerIdentity",
                code=ManagedSnsErrorCode.INVALID_RESPONSE,
                retryable=True,
            )
        # The caller ARN looks like arn:<partition>:sts::<account>:assumed-role/...
        arn_parts = str(response.get("Arn") or "").split(":")
        partition = arn_parts[1] if len(arn_parts) > 1 and arn_parts[1] else "aws"
        return AwsCallerIdentity(partition=partition, account_id=account_id)
