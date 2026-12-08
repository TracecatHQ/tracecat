"""Compile expression dependencies without reading runtime action results."""

import hashlib
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

import orjson
from cachetools import TTLCache
from lark import Token, Tree

from tracecat.dsl.common import DSLInput
from tracecat.dsl.schemas import DSLDependencyPlan
from tracecat.exceptions import TracecatExpressionError
from tracecat.expressions.core import Expression, ExprExtractor
from tracecat.parse import traverse_expressions

_ACTION_REF_PATTERN = re.compile(r"^\.([a-z0-9_]+)(?=\.|\[|$)")
_DEFAULT_PLAN_CACHE_MAXSIZE = 512
_DEFAULT_PLAN_CACHE_TTL_SECONDS = 3600.0
# 64 KiB covers typical 60-action workflows (~22 KiB) with ~3x headroom while
# excluding dense 150-300 action DAGs (~236 KiB-1.6 MiB) so 512 cached entries
# stay within a few tens of MiB of worker RAM.
_DEFAULT_MAX_CACHED_PAYLOAD_BYTES = 64 * 1024


class _ActionRefExtractor(ExprExtractor[set[str]]):
    def __init__(self) -> None:
        self._refs: set[str] = set()

    def results(self) -> set[str]:
        return self._refs

    def actions(self, node: Tree[Token]) -> None:
        path = node.children[0]
        if not isinstance(path, Token) or not (
            match := _ACTION_REF_PATTERN.match(path)
        ):
            raise TracecatExpressionError(
                "Action references must use ACTIONS.<action_ref> syntax"
            )
        # Named JSONPath operators can leave the selected action (e.g. `parent`).
        # Conservatively skip compilation rather than omit cross-action reads.
        if "`" in path:
            raise TracecatExpressionError(
                "Named JSONPath operators require the original action context"
            )
        self._refs.add(match[1])


def _action_refs(obj: Any, valid_refs: set[str]) -> list[str]:
    extractor = _ActionRefExtractor()
    for expression in traverse_expressions(obj):
        Expression(expression, visitor=extractor).visit()
    refs = extractor.results()
    if unknown := refs - valid_refs:
        raise TracecatExpressionError(
            f"Expressions reference unknown actions: {', '.join(sorted(unknown))}"
        )
    # Stable ordering for activity results and subsequent context construction.
    return sorted(refs)


def _clone_dependency_plan(plan: DSLDependencyPlan) -> DSLDependencyPlan:
    """Return an isolated copy so callers cannot mutate cached plan entries."""
    return DSLDependencyPlan.model_construct(
        _fields_set={"actions", "returns"},
        actions={ref: deps.copy() for ref, deps in plan.actions.items()},
        returns=plan.returns.copy(),
    )


def compile_dsl_dependencies(dsl: DSLInput) -> DSLDependencyPlan:
    """Extract direct action dependencies separately for each consumer."""
    valid_refs = {action.ref for action in dsl.actions}
    return DSLDependencyPlan(
        actions={
            action.ref: _action_refs(action.model_dump(), valid_refs)
            for action in dsl.actions
        },
        returns=_action_refs(dsl.returns, valid_refs),
    )


def compile_dsl_dependencies_from_mapping(
    raw_dsl: Mapping[str, Any],
) -> DSLDependencyPlan:
    """Extract direct action dependencies from a decoded DSL payload mapping.

    Skips re-validating ``DSLInput`` (which parses every action expression a
    second time) when compiling dependencies from an already-validated workflow
    payload.
    """
    actions = raw_dsl.get("actions")
    if not isinstance(actions, list):
        raise ValueError("DSL payload must define a list of actions")
    valid_refs: set[str] = set()
    parsed_actions: list[tuple[str, Mapping[str, Any]]] = []
    for action in actions:
        if not isinstance(action, Mapping):
            raise ValueError("DSL action entries must be mappings")
        ref = action.get("ref")
        if not isinstance(ref, str) or not ref:
            raise ValueError("DSL action entries must define a non-empty string ref")
        if ref in valid_refs:
            raise ValueError(f"Duplicate action ref in DSL payload: {ref!r}")
        valid_refs.add(ref)
        parsed_actions.append((ref, action))
    return DSLDependencyPlan(
        actions={
            ref: _action_refs(action, valid_refs) for ref, action in parsed_actions
        },
        returns=_action_refs(raw_dsl.get("returns"), valid_refs),
    )


class DSLDependencyPlanCache:
    """Bounded, thread-safe TTL cache for compiled DSL dependency plans."""

    def __init__(
        self,
        *,
        maxsize: int = _DEFAULT_PLAN_CACHE_MAXSIZE,
        ttl: float = _DEFAULT_PLAN_CACHE_TTL_SECONDS,
        max_payload_bytes: int = _DEFAULT_MAX_CACHED_PAYLOAD_BYTES,
        timer: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._max_payload_bytes = max_payload_bytes
        self._cache: TTLCache[bytes, DSLDependencyPlan] = TTLCache(  # ty: ignore[invalid-type-form]
            maxsize=maxsize,
            ttl=ttl,
            timer=timer,
        )

    def compile_payload(self, payload_bytes: bytes) -> DSLDependencyPlan:
        """Decode and compile a serialized DSL payload, caching bounded successes."""
        cacheable = len(payload_bytes) <= self._max_payload_bytes
        digest = hashlib.sha256(payload_bytes).digest() if cacheable else None
        if digest is not None:
            with self._lock:
                cached = self._cache.get(digest)
                if cached is not None:
                    return _clone_dependency_plan(cached)

        raw_dsl = orjson.loads(payload_bytes)
        if not isinstance(raw_dsl, Mapping):
            raise ValueError("DSL payload must decode to a mapping")
        plan = compile_dsl_dependencies_from_mapping(raw_dsl)
        if digest is not None:
            with self._lock:
                self._cache[digest] = _clone_dependency_plan(plan)
            return _clone_dependency_plan(plan)
        return plan

    def clear(self) -> None:
        """Clear all cached dependency plans."""
        with self._lock:
            self._cache.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._cache)


_dependency_plan_cache = DSLDependencyPlanCache()


def compile_dsl_dependencies_payload(payload_bytes: bytes) -> DSLDependencyPlan:
    """Compile dependencies from serialized JSON bytes using the shared cache."""
    return _dependency_plan_cache.compile_payload(payload_bytes)


def clear_dsl_dependency_plan_cache() -> None:
    """Clear the shared DSL dependency plan TTL cache."""
    _dependency_plan_cache.clear()
