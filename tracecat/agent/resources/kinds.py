"""Registry of resource kinds agents can be bound to."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tracecat.agent.resources.case import CaseResourceKind
from tracecat.agent.resources.spec import ResourceKindSpec
from tracecat.agent.resources.table import TableResourceKind
from tracecat.agent.resources.types import ResourceKind

RESOURCE_KINDS: Mapping[ResourceKind, ResourceKindSpec[Any]] = {
    spec.kind: spec for spec in (TableResourceKind(), CaseResourceKind())
}
