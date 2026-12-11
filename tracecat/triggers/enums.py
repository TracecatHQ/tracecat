"""Enums for event sources, triggers and trigger bindings."""

from enum import StrEnum


class EventSourceKind(StrEnum):
    """How a source's events arrive and are verified."""

    AWS_SNS = "aws_sns"
    AWS_SNS_MANAGED = "aws_sns_managed"


class TriggerKind(StrEnum):
    """What a trigger listens to. Each kind has its own source and config."""

    OBJECT_STORAGE = "object_storage"
    SCHEDULE = "schedule"
    WEBHOOK = "webhook"
    CASE_TRIGGER = "case_trigger"
    TABLE = "table"


class TableTriggerOperation(StrEnum):
    """A row change a ``table`` trigger fires on."""

    INSERT = "insert"
    UPDATE = "update"


class TriggerStatus(StrEnum):
    """Whether a source, trigger or binding takes part in dispatch."""

    ONLINE = "online"
    OFFLINE = "offline"


class SubscriptionStatus(StrEnum):
    """State of the provider subscription that feeds an event source."""

    PENDING = "pending"
    CONFIRMED = "confirmed"


class ProvisioningStatus(StrEnum):
    """Lifecycle state of an event source's platform-managed external resource.

    Bring-your-own sources (``aws_sns``) have no platform-managed resource and
    stay ``ready``. Managed sources start ``pending``, transition to ``ready``
    or ``failed``, and move to ``deleting`` during asynchronous teardown.
    """

    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    DELETING = "deleting"


class TriggerTargetType(StrEnum):
    """What a trigger binding starts."""

    WORKFLOW = "workflow"
    AGENT = "agent"


class TriggerBindingHealth(StrEnum):
    """Whether a binding's target can start when an event arrives."""

    OK = "ok"
    CANNOT_START = "cannot_start"


class TriggerErrorCode(StrEnum):
    """Why a trigger operation was refused."""

    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    INVALID = "invalid"


class BindingChange(StrEnum):
    """What a write did to one trigger binding."""

    CREATED = "created"
    UPDATED = "updated"
    DELETED = "deleted"
