"""Discover installed agent backends without replacing Tracecat modules."""

import re
from collections.abc import Mapping
from functools import lru_cache
from importlib.metadata import EntryPoint, entry_points
from types import MappingProxyType
from typing import Any

from temporalio import workflow

from tracecat.agent.backends.base import AgentBackend
from tracecat.agent.backends.constants import AGENT_BACKEND_ENTRY_POINT_GROUP
from tracecat.agent.backends.types import SessionHistoryAdapter
from tracecat.exceptions import TracecatValidationError

DEFAULT_AGENT_BACKEND = "oss"


def _validate_backend(identifier: str, backend: AgentBackend[Any, Any]) -> None:
    """Reject incomplete installed providers before exposing them to requests."""
    # Plugin annotations do not enforce attribute presence at runtime. Dynamic
    # inspection here gives missing and malformed fields the same clear error.
    for field in ("name", "task_queue"):
        value: object = getattr(backend, field, None)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"Agent backend {identifier}: {field} must be a nonempty string"
            )
    default_harness: object = getattr(backend, "default_harness", None)
    if not isinstance(default_harness, str):
        raise TypeError(f"Agent backend {identifier}: default_harness must be a string")
    supported_harnesses: object = getattr(backend, "supported_harnesses", None)
    if not isinstance(supported_harnesses, frozenset):
        raise TypeError(
            f"Agent backend {identifier}: supported_harnesses must be a frozenset"
        )
    if not supported_harnesses or default_harness not in supported_harnesses:
        raise ValueError(f"Invalid default harness for agent backend: {identifier}")
    for harness in supported_harnesses:
        if not isinstance(harness, str):
            raise TypeError(
                f"Agent backend {identifier}: supported_harnesses must contain only strings"
            )
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,49}", harness):
            raise ValueError(
                f"Invalid harness identifier for agent backend: {identifier}"
            )
    for flag in (
        "subagent_approvals",
        "steering",
        "enqueuing",
        "withdrawing",
        "listing_pending",
        "caller_owned_turns",
    ):
        if not isinstance(getattr(backend, flag, None), bool):
            raise TypeError(f"Agent backend {identifier}: {flag} must be a bool")
    if backend.steering and type(backend).steer is AgentBackend.steer:
        raise TypeError(f"Agent backend {identifier}: steering requires a steer method")
    if backend.enqueuing and type(backend).enqueue is AgentBackend.enqueue:
        raise TypeError(
            f"Agent backend {identifier}: enqueuing requires an enqueue method"
        )
    if backend.withdrawing and type(backend).withdraw is AgentBackend.withdraw:
        raise TypeError(
            f"Agent backend {identifier}: withdrawing requires a withdraw method"
        )
    if (
        backend.listing_pending
        and type(backend).list_pending is AgentBackend.list_pending
    ):
        raise TypeError(
            f"Agent backend {identifier}: listing_pending requires a list_pending method"
        )
    if (
        backend.caller_owned_turns
        and type(backend).parse_turn_result is AgentBackend.parse_turn_result
    ):
        raise TypeError(
            f"Agent backend {identifier}: caller_owned_turns requires a parse_turn_result method"
        )

    # Inspect the workflow dynamically for the same missing-attribute boundary.
    workflow_class: object = getattr(backend, "workflow", None)
    if not isinstance(workflow_class, type):
        raise TypeError(f"Agent backend {identifier}: workflow must be a class")
    for method in ("run", "set_approvals", "request_cancel"):
        if not callable(getattr(workflow_class, method, None)):
            raise TypeError(
                f"Agent backend {identifier}: workflow.{method} must be callable"
            )
    # Check the same definitions consumed by Temporal's client and worker.
    # Callable methods alone do not establish a registered workflow or update.
    definition = workflow._Definition.from_class(workflow_class)
    if definition is None or definition.name is None:
        raise TypeError(
            f"Agent backend {identifier}: workflow requires a named @workflow.defn"
        )
    if (
        definition.run_fn is not workflow_class.run  # ty: ignore[missing-attribute]
        or workflow._Definition.from_run_fn(workflow_class.run) is not definition  # ty: ignore[missing-attribute]
    ):
        raise TypeError(
            f"Agent backend {identifier}: workflow.run must be the @workflow.run entry point"
        )
    for method in ("set_approvals", "request_cancel"):
        handler = getattr(workflow_class, method)
        if not isinstance(handler, workflow.UpdateMethodMultiParam) or not any(
            update.fn is handler and update.name is not None
            for update in definition.updates.values()
        ):
            raise TypeError(
                f"Agent backend {identifier}: workflow.{method} requires a registered @workflow.update"
            )
    if backend.history is not None and not isinstance(
        backend.history, SessionHistoryAdapter
    ):
        raise TypeError(f"Invalid session history adapter: {identifier}")


@lru_cache(maxsize=1)
def get_agent_backends() -> Mapping[str, AgentBackend[Any, Any]]:
    """Load trusted installed factories once; reject conflicting registrations."""
    backends: dict[str, AgentBackend[Any, Any]] = {}
    # Load the built-in factory lazily too: its workflow imports session services.
    builtin = EntryPoint(
        name=DEFAULT_AGENT_BACKEND,
        value="tracecat.agent.backends.default:DefaultBackend",
        group=AGENT_BACKEND_ENTRY_POINT_GROUP,
    )
    installed = sorted(
        entry_points(group=AGENT_BACKEND_ENTRY_POINT_GROUP), key=lambda ep: ep.name
    )
    for entry in (builtin, *installed):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,49}", entry.name):
            raise ValueError(f"Invalid agent backend identifier: {entry.name}")
        if entry.name in backends:
            raise ValueError(f"Duplicate agent backend: {entry.name}")
        factory = entry.load()
        if not callable(factory):
            raise TypeError(f"Agent backend {entry.name} must expose a factory")
        backend = factory()
        if not isinstance(backend, AgentBackend):
            raise TypeError(f"Invalid agent backend contract: {entry.name}")
        _validate_backend(entry.name, backend)
        backends[entry.name] = backend
    return MappingProxyType(backends)


def find_agent_backend(identifier: str | None) -> AgentBackend[Any, Any] | None:
    """Find an installed provider for reads, including disabled providers.

    A persisted session can outlive its installed plugin. Return None in that
    case so reads can report unavailability without routing to another backend.
    Execution must use get_agent_backend(), which raises if unavailable.
    """
    key = DEFAULT_AGENT_BACKEND if identifier is None else identifier
    return get_agent_backends().get(key)


def subagent_approvals_available() -> bool:
    """Whether an enabled backend can run preset subagents that require approval.

    Presets are not bound to a backend, so authoring accepts such subagents when
    any enabled backend can run them. Each backend still enforces its own rule
    when it resolves subagents for a turn.
    """
    return any(
        backend.subagent_approvals and backend.is_enabled()
        for backend in get_agent_backends().values()
    )


def get_agent_backend(
    identifier: str | None, *, harness_type: str | None = None
) -> AgentBackend[Any, Any]:
    """Resolve an executable backend and validate its selected harness."""
    backend = find_agent_backend(identifier)
    if backend is None or not backend.is_enabled():
        raise TracecatValidationError("Agent backend is unavailable")
    if harness_type is not None and harness_type not in backend.supported_harnesses:
        raise TracecatValidationError("Session harness is unsupported by its backend")
    return backend


def get_workflow_type(backend: AgentBackend[Any, Any]) -> str:
    """Return the registered Temporal workflow type of a backend's turn workflow.

    Callers that start a turn as their own child use the type name, so they
    never import another backend's workflow class. Discovery already rejected
    workflows without a named definition.
    """
    name = workflow._Definition.must_from_class(backend.workflow).name
    if name is None:
        raise TypeError("Agent backend workflow requires a named @workflow.defn")
    return name


def agent_backend_available(identifier: str | None, harness_type: str | None) -> bool:
    """Whether the installed provider can execute this session."""
    backend = find_agent_backend(identifier)
    return (
        backend is not None
        and backend.is_enabled()
        and (harness_type is None or harness_type in backend.supported_harnesses)
    )
