"""Domain helpers shared by the trigger API, ingest and dispatch."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass

import meteorjson as orjson

from tracecat import config
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    BindingChange,
    EventSourceKind,
    TriggerKind,
    TriggerTargetType,
)

# Public ingest path per source kind. Customers are handed URLs under these,
# so a path must not change once released.
INGEST_PATH_BY_SOURCE_KIND: dict[EventSourceKind, str] = {
    EventSourceKind.AWS_SNS: "/ingest/sns",
    EventSourceKind.AWS_SNS_MANAGED: "/ingest/sns",
}

# The kinds whose trigger belongs to one workflow (its own workflow) and
# starts only that workflow without the ``trigger_targets`` plan feature.
# With it, such a trigger may start other targets too, and may exist without
# a workflow of its own. Object storage triggers start any targets under
# their kind's own feature.
TARGETS_ENTITLEMENT_BY_TRIGGER_KIND: dict[TriggerKind, Entitlement] = {
    TriggerKind.SCHEDULE: Entitlement.TRIGGER_TARGETS,
    TriggerKind.WEBHOOK: Entitlement.TRIGGER_TARGETS,
    TriggerKind.CASE_TRIGGER: Entitlement.TRIGGER_TARGETS,
}

# Binding a target means every matching event runs it, so the caller needs
# the right to run it as well as ``trigger:update``.
EXECUTE_SCOPE_BY_TARGET: dict[TriggerTargetType, str] = {
    TriggerTargetType.WORKFLOW: "workflow:execute",
    TriggerTargetType.AGENT: "agent:execute",
}

# Built-in target types: a binding of a trigger extension's target type feeds
# another trigger, and readers of built-in targets keep to these.
KNOWN_TARGET_TYPES: tuple[str, ...] = tuple(
    target.value for target in TriggerTargetType
)


@dataclass(frozen=True, slots=True)
class TargetsChange:
    """One write to a trigger's bindings, as the "targets changed" hooks see it.

    The hooks run after the write is flushed and before it commits, so the
    bindings read in the transaction already show it.
    """

    trigger_id: uuid.UUID
    kind: TriggerKind
    binding_id: uuid.UUID
    change: BindingChange
    target_type: TriggerTargetType
    workflow_id: uuid.UUID | None
    """The bound workflow, for a workflow binding."""
    makes_live: bool
    """Whether the write puts a target to work: a new binding, or one turned
    online or given a new instruction. Removing a target or turning it off
    does not."""


def event_source_endpoint_url(kind: EventSourceKind, endpoint_token: str) -> str:
    """The HTTPS endpoint a customer points their feed at.

    Built only from the source's kind, its stored token and the public API
    URL, so it stays the same across signing-key rotations and app releases.
    """
    path = INGEST_PATH_BY_SOURCE_KIND[kind]
    return f"{config.TRACECAT__PUBLIC_API_URL.rstrip('/')}{path}/{endpoint_token}"


def build_occurrence_key(
    *, bucket: str, key: str, version_id: str | None, sequencer: str | None
) -> str:
    """Identify one object event, for dedupe and for fixed run IDs.

    S3 gives no event ID that survives redelivery, so the key is built from
    what does: bucket, object key, version and the S3 sequencer. It is hashed
    so the unique index stays fixed-width (object keys run to 1024 bytes).

    Returns:
        A 64-character sha256 hex digest.
    """
    canonical = orjson.dumps([bucket, key, version_id, sequencer])
    return hashlib.sha256(canonical).hexdigest()
