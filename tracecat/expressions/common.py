import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Any, TypeVar

import jsonpath_ng.jsonpath as jsonpath_nodes
from jsonpath_ng.exceptions import JsonPathParserError
from jsonpath_ng.ext.parser import ExtentedJsonPathParser

from tracecat.exceptions import TracecatExpressionError
from tracecat.logger import logger

# jsonpath_ng builds a new PLY parser per parse() call, and without a shipped
# parsetab module every call re-imports the missing table module and regenerates
# the LALR table. That import-lock traffic can deadlock the process if a Temporal
# activity thread is cancelled while holding the import lock. Build one parser at
# module import time and serialize access: PLY's LRParser mutates shared state
# during parse and is not thread-safe. Callers treat parsed expression trees as
# read-only, so sharing them across threads is safe.
_JSONPATH_PARSER = ExtentedJsonPathParser()
_JSONPATH_PARSER_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class _CachedJsonPath:
    """Cached parsed JSONPath expression and precomputed filter flag."""

    parsed: jsonpath_nodes.JSONPath
    has_filter: bool


# functools.lru_cache may execute the wrapped function multiple times for
# concurrent misses. Separate cache and parser locks keep hits from waiting on
# parsing, while the second cache lookup coalesces cacheable misses. These limits
# affect retention only; longer JSONPaths remain valid and parse without caching.
_JSONPATH_CACHE_MAXSIZE = 1024
_JSONPATH_CACHE_MAX_EXPR_LENGTH = 256
_JSONPATH_CACHE: OrderedDict[str, _CachedJsonPath] = OrderedDict()
_JSONPATH_CACHE_LOCK = threading.Lock()


def _contains_filter(path: jsonpath_nodes.JSONPath) -> bool:
    """Return True if any node in a parsed JSONPath AST carries a filter."""
    stack: list[jsonpath_nodes.JSONPath] = [path]
    while stack:
        current = stack.pop()
        if hasattr(current, "filter_expr"):
            return True

        # jsonpath_ng exposes heterogeneous child attributes across node subclasses.
        for child in (
            getattr(current, "left", None),
            getattr(current, "right", None),
            getattr(current, "child", None),
            getattr(current, "expression", None),
        ):
            if isinstance(child, jsonpath_nodes.JSONPath):
                stack.append(child)

        for children in (
            getattr(current, "fields", None),
            getattr(current, "fields_list", None),
            getattr(current, "components", None),
        ):
            if isinstance(children, list | tuple):
                stack.extend(
                    child
                    for child in children
                    if isinstance(child, jsonpath_nodes.JSONPath)
                )

    return False


def _get_cached_jsonpath(expr: str) -> _CachedJsonPath | None:
    """Return a cached JSONPath entry and update its LRU position."""
    with _JSONPATH_CACHE_LOCK:
        entry = _JSONPATH_CACHE.get(expr)
        if entry is not None:
            _JSONPATH_CACHE.move_to_end(expr)
        return entry


def _cache_jsonpath(expr: str, entry: _CachedJsonPath) -> None:
    """Cache a JSONPath entry, evicting the least recently used entry if full."""
    with _JSONPATH_CACHE_LOCK:
        _JSONPATH_CACHE[expr] = entry
        _JSONPATH_CACHE.move_to_end(expr)
        if len(_JSONPATH_CACHE) > _JSONPATH_CACHE_MAXSIZE:
            _JSONPATH_CACHE.popitem(last=False)


def _parse_jsonpath_with_meta(expr: str) -> _CachedJsonPath:
    """Parse a JSONPath and precompute whether it contains a filter expression."""
    cacheable = len(expr) <= _JSONPATH_CACHE_MAX_EXPR_LENGTH
    if cacheable and (entry := _get_cached_jsonpath(expr)) is not None:
        return entry

    with _JSONPATH_PARSER_LOCK:
        # Another thread may have populated the cache while this thread waited.
        if cacheable and (entry := _get_cached_jsonpath(expr)) is not None:
            return entry

        parsed = _JSONPATH_PARSER.parse(expr)
        has_filter = "[?(" in expr or "[?@" in expr or _contains_filter(parsed)
        entry = _CachedJsonPath(parsed=parsed, has_filter=has_filter)
        if cacheable:
            _cache_jsonpath(expr, entry)
        return entry


def parse_jsonpath(expr: str) -> jsonpath_nodes.JSONPath:
    """Parse a JSONPath using the shared process-wide parser.

    Expressions exceeding the cache admission limit remain valid and are parsed
    without being retained.
    """
    return _parse_jsonpath_with_meta(expr).parsed


# Maximum number of key segments allowed after the variable name in VARS expressions.
# This is currently limited to support `VARS.<name>.<key>` paths, and can be increased
# when deeper variable nesting is officially supported.
MAX_VARS_PATH_DEPTH = 1


class TracecatEnum(StrEnum):
    def __repr__(self) -> str:
        return str(self)


class ExprContext(TracecatEnum):
    """Expression contexts."""

    # Global contexts
    ACTIONS = "ACTIONS"
    """Actions context"""

    SECRETS = "SECRETS"
    """Secrets context"""

    VARS = "VARS"
    """Workspace variables context"""

    FN = "FN"
    """Function context"""

    ENV = "ENV"
    """Environment context"""

    TRIGGER = "TRIGGER"
    """Trigger context"""

    RUN = "RUN"
    """The run a response action's revert args are evaluated against"""
    # Action-local variables
    LOCAL_VARS = "var"
    """Action-local variables context"""

    TEMPLATE_ACTION_INPUTS = "inputs"
    """Template action inputs context"""

    TEMPLATE_ACTION_STEPS = "steps"
    """Template action steps context"""


class ExprType(TracecatEnum):
    GENERIC = auto()
    ACTION = auto()
    SECRET = auto()
    FUNCTION = auto()
    INPUT = auto()
    ENV = auto()
    LOCAL_VARS = auto()
    LITERAL = auto()
    TYPECAST = auto()
    ITERATOR = auto()
    TERNARY = auto()
    TRIGGER = auto()
    RUN = auto()
    TEMPLATE_ACTION_STEP = auto()
    TEMPLATE_ACTION_INPUT = auto()
    VARIABLE = auto()


VISITOR_NODE_TO_EXPR_TYPE = {
    "expression": ExprType.GENERIC,
    "actions": ExprType.ACTION,
    "secrets": ExprType.SECRET,
    "vars": ExprType.VARIABLE,
    "function": ExprType.FUNCTION,
    "inputs": ExprType.INPUT,
    "env": ExprType.ENV,
    "local_vars": ExprType.LOCAL_VARS,
    "literal": ExprType.LITERAL,
    "typecast": ExprType.TYPECAST,
    "iterator": ExprType.ITERATOR,
    "ternary": ExprType.TERNARY,
    "trigger": ExprType.TRIGGER,
    "run": ExprType.RUN,
}


@dataclass
class IterableExpr[T]:
    """An expression that represents an iterable collection."""

    iterator: str
    collection: Iterable[T]

    def __iter__(self) -> Iterator[tuple[str, T]]:
        for item in self.collection:
            yield self.iterator, item


type JSONPathFinder = Callable[
    [jsonpath_nodes.JSONPath, Any], list[jsonpath_nodes.DatumInContext]
]


K = TypeVar("K", str, StrEnum)
ExprOperand = Mapping[K, Any]


def _expr_with_context(expr: str, context_type: ExprContext | None) -> str:
    return f"{context_type}.{expr}" if context_type else expr


def eval_jsonpath(
    expr: str,
    operand: Mapping[str | StrEnum, Any],
    *,
    context_type: ExprContext | None = None,
    strict: bool = False,
    find: JSONPathFinder | None = None,
) -> Any | None:
    """Evaluate a jsonpath expression on the target object (operand)."""

    if operand is None or not isinstance(operand, dict | list):
        logger.error(
            "Invalid operand for jsonpath", operand_type=type(operand).__name__
        )
        raise TracecatExpressionError(
            f"A dict or list operand is required as jsonpath target. Got {type(operand)}"
        )
    try:
        # Try to evaluate the expression
        cached_jsonpath = _parse_jsonpath_with_meta(expr)
    except JsonPathParserError as e:
        # Paths can carry literal credentials typed into a template.
        logger.error("Invalid jsonpath expression", context_type=context_type)
        formatted_expr = _expr_with_context(expr, context_type)
        raise TracecatExpressionError(f"Invalid jsonpath {formatted_expr!r}") from e
    jsonpath_expr = cached_jsonpath.parsed
    found = (
        jsonpath_expr.find(operand) if find is None else find(jsonpath_expr, operand)
    )
    matches = [match.value for match in found]

    has_wildcard = "[*]" in expr
    has_filter = cached_jsonpath.has_filter

    if len(matches) > 1 or has_wildcard or has_filter:
        # If there are multiple matches or array wildcard, return the list
        return matches
    elif len(matches) == 1:
        # If there is a non-array wildcard single match, return the value
        return matches[0]
    else:
        # We should only reach this point if the jsonpath didn't match
        # If there are no matches, raise an error if strict is True

        if strict:
            # We know that if this function is called, there was a templated field.
            # Therefore, it means the jsonpath was valid but there was no match.
            # Operands may contain sensitive values and paths may carry
            # literals, so log only the context and report the expression.
            logger.error("Jsonpath no match", context_type=context_type)
            formatted_expr = _expr_with_context(expr, context_type)
            raise TracecatExpressionError(
                f"Couldn't resolve expression {formatted_expr!r} in the context",
                detail={"expression": formatted_expr},
            )
        # Return None instead of empty list
        return None
