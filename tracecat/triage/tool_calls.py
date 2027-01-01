"""Caps, classifies and labels the tool calls stored on a triage run.

Everything here is deterministic and knows no tool by name: it works from
the shape of the arguments and the result, so a tool never seen before is
stored and shown the same way as a built-in one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import orjson

from tracecat.triage.constants import (
    CASE_ACTION_PREFIX,
    CASE_WRITE_VERBS,
    HOUSEKEEPING_TOOLS,
    MAX_DISPLAY_VALUE_CHARS,
    MAX_TOOL_ARGUMENTS_BYTES,
    MAX_TOOL_RESULT_BYTES,
    MAX_TOOL_RESULT_ROWS,
    MAX_TOOL_VALUE_CHARS,
    TOOL_CALL_ID_PREFIX,
)
from tracecat.triage.enums import ToolCallKind, ToolCallStatus, ToolResultKind
from tracecat.triage.paths import PathError, normalize_path, resolve_path

_ELLIPSIS = "..."
_MAX_DEPTH = 8
_MAX_OBJECT_KEYS = 200
_ARGUMENT_VALUE_CAPS = (MAX_TOOL_VALUE_CHARS, 1_000, 200, 40)
_PREVIEW_CHARS = 200

USER_MCP_PREFIX = "mcp__"
INTERNAL_PREFIX = "internal."
TRACECAT_INTEGRATION = "Tracecat"

# Argument names that usually hold what the tool was asked, most specific
# first, with the label shown next to the value.
_INPUT_LABELS: tuple[tuple[str, str], ...] = (
    ("sql", "SQL"),
    ("kql", "KQL"),
    ("spl", "SPL"),
    ("esql", "ES|QL"),
    ("eql", "EQL"),
    ("lucene", "Lucene"),
    ("query", "Query"),
    ("search", "Search"),
    ("q", "Query"),
    ("filter", "Filter"),
    ("ioc", "IOC"),
    ("indicator", "IOC"),
    ("observable", "IOC"),
    ("ip_address", "IP"),
    ("ip", "IP"),
    ("domain", "Domain"),
    ("url", "URL"),
    ("file_hash", "Hash"),
    ("hash", "Hash"),
    ("sha256", "SHA-256"),
    ("sha1", "SHA-1"),
    ("md5", "MD5"),
    ("email", "Email"),
    ("hostname", "Host"),
    ("host", "Host"),
    ("username", "User"),
    ("user", "User"),
    ("sources", "Sources"),
)
# Words in a tool name that say which language a generic ``query`` is in.
_QUERY_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("kql", "KQL"),
    ("kusto", "KQL"),
    ("sentinel", "KQL"),
    ("defender", "KQL"),
    ("log_analytics", "KQL"),
    ("splunk", "SPL"),
    ("spl", "SPL"),
    ("sql", "SQL"),
    ("duckdb", "SQL"),
    ("athena", "SQL"),
    ("snowflake", "SQL"),
    ("bigquery", "SQL"),
)
_GENERIC_QUERY_KEYS = frozenset({"query", "search", "q"})


@dataclass(frozen=True, slots=True)
class CappedArguments:
    value: dict[str, Any]
    truncated: bool


@dataclass(frozen=True, slots=True)
class CappedResult:
    value: Any
    kind: ToolResultKind
    truncated: bool
    size: int
    """Rows of a table result, else characters of the result as returned."""


@dataclass(frozen=True, slots=True)
class ToolInput:
    """The argument shown as a tool call's query or input."""

    path: str
    label: str
    value: str
    truncated: bool


@dataclass(frozen=True, slots=True)
class ToolIdentity:
    kind: ToolCallKind
    display_name: str
    integration: str | None


def _cut(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[: max_chars - len(_ELLIPSIS)] + _ELLIPSIS, True


def _shrink(value: object, max_chars: int, depth: int = 0) -> tuple[Any, bool]:
    """A JSON-safe copy with long strings, long lists and deep nesting cut."""
    if value is None or isinstance(value, bool | int | float):
        return value, False
    if isinstance(value, str):
        return _cut(value, max_chars)
    if depth >= _MAX_DEPTH:
        return _cut(orjson.dumps(value, default=str).decode(), max_chars)[0], True
    if isinstance(value, Mapping):
        truncated = len(value) > _MAX_OBJECT_KEYS
        shrunk: dict[str, Any] = {}
        for key in list(value)[:_MAX_OBJECT_KEYS]:
            shrunk[str(key)], cut = _shrink(value[key], max_chars, depth + 1)
            truncated = truncated or cut
        return shrunk, truncated
    if isinstance(value, list | tuple):
        truncated = len(value) > MAX_TOOL_RESULT_ROWS
        items: list[Any] = []
        for item in value[:MAX_TOOL_RESULT_ROWS]:
            kept, cut = _shrink(item, max_chars, depth + 1)
            items.append(kept)
            truncated = truncated or cut
        return items, truncated
    return _cut(str(value), max_chars)


def _size(value: object) -> int:
    return len(orjson.dumps(value, default=str))


def cap_arguments(arguments: Mapping[str, Any]) -> CappedArguments:
    """Cut tool arguments to the stored size, keeping every top-level key.

    Keys survive so an argument path still resolves; only values are cut,
    harder on each pass until the whole fits.
    """
    shrunk: dict[str, Any] = {}
    truncated = False
    for max_chars in _ARGUMENT_VALUE_CAPS:
        shrunk, truncated = _shrink(dict(arguments), max_chars)
        if _size(shrunk) <= MAX_TOOL_ARGUMENTS_BYTES:
            return CappedArguments(value=shrunk, truncated=truncated)
    return CappedArguments(value=dict.fromkeys(shrunk, _ELLIPSIS), truncated=True)


def result_kind(value: object) -> ToolResultKind:
    """The shape of a stored result."""
    match value:
        case None | "" | []:
            return ToolResultKind.EMPTY
        case str():
            return ToolResultKind.TEXT
        case Mapping():
            return ToolResultKind.OBJECT
        case list() if all(isinstance(item, Mapping) for item in value):
            return ToolResultKind.TABLE
        case _:
            return ToolResultKind.SCALAR


def parse_tool_output(output: object) -> object:
    """A tool's returned text as JSON when it is JSON, else unchanged."""
    if not isinstance(output, str):
        return output
    text = output.strip()
    if not text or text[0] not in '[{"' and text not in ("null", "true", "false"):
        # Not a JSON container or literal; numbers stay text on purpose.
        return output
    try:
        return orjson.loads(text)
    except orjson.JSONDecodeError:
        return output


def cap_result(output: object) -> CappedResult:
    """Cut a tool result to the stored size and classify its shape.

    A list keeps its first rows in order, so a stored row's index is its
    index in what the tool returned. An object or other value too large to
    keep structured is stored as cut text.
    """
    value = parse_tool_output(output)
    kind = result_kind(value)
    if isinstance(value, list):
        size = len(value)
    elif isinstance(output, str):
        size = len(output)
    else:
        size = len(orjson.dumps(value, default=str).decode())
    shrunk, truncated = _shrink(value, MAX_TOOL_VALUE_CHARS)
    if isinstance(shrunk, list):
        kept: list[Any] = []
        used = 2
        for item in shrunk:
            used += _size(item) + 1
            if used > MAX_TOOL_RESULT_BYTES:
                truncated = True
                break
            kept.append(item)
        return CappedResult(value=kept, kind=kind, truncated=truncated, size=size)
    if _size(shrunk) <= MAX_TOOL_RESULT_BYTES:
        return CappedResult(value=shrunk, kind=kind, truncated=truncated, size=size)
    text = shrunk if isinstance(shrunk, str) else orjson.dumps(shrunk).decode()
    return CappedResult(
        value=_cut(text, MAX_TOOL_RESULT_BYTES // 4)[0],
        kind=ToolResultKind.TEXT,
        truncated=True,
        size=size,
    )


def display_value(value: object) -> tuple[str, bool]:
    """A stored value as the text shown to analysts, and whether it was cut."""
    text = value if isinstance(value, str) else orjson.dumps(value).decode()
    return _cut(text, MAX_DISPLAY_VALUE_CHARS)


def humanize(name: str) -> str:
    """``lookup_ip_address`` as ``Lookup ip address``."""
    words = name.replace("-", " ").replace("_", " ").split()
    return " ".join(words).capitalize() if words else name


def _shown(value: object) -> bool:
    """Whether a value is worth showing as the input: a non-empty scalar or list."""
    match value:
        case bool() | None | "" | [] | Mapping():
            return False
        case str() | int() | float():
            return True
        case list():
            return all(isinstance(item, str | int | float) for item in value)
        case _:
            return False


def input_label(key: str, tool_name: str) -> str:
    """The label for an argument: a known query language, else the key's name."""
    lowered = key.lower()
    if lowered in _GENERIC_QUERY_KEYS:
        tool = tool_name.lower()
        for word, language in _QUERY_LANGUAGES:
            if word in tool:
                return language
    for name, label in _INPUT_LABELS:
        if lowered == name:
            return label
    return humanize(key)


def fallback_input(tool_name: str, arguments: Mapping[str, Any]) -> ToolInput | None:
    """Pick the argument to show as a call's input when the model named none.

    A well-known argument name wins (``sql``, ``query``, ``ioc``, ``ip``
    ...), then the longest string argument, then any other scalar. None
    when the call has no argument worth showing.
    """
    by_lowered = {key.lower(): key for key in arguments}
    chosen: str | None = None
    for name, _ in _INPUT_LABELS:
        if (key := by_lowered.get(name)) is not None and _shown(arguments[key]):
            chosen = key
            break
    if chosen is None:
        strings = [
            key for key, value in arguments.items() if isinstance(value, str) and value
        ]
        others = [key for key, value in arguments.items() if _shown(value)]
        if strings:
            chosen = max(strings, key=lambda key: len(arguments[key]))
        elif others:
            chosen = others[0]
    if chosen is None:
        return None
    value, truncated = display_value(arguments[chosen])
    return ToolInput(
        path=normalize_path(f"['{_quote(chosen)}']"),
        label=input_label(chosen, tool_name),
        value=value,
        truncated=truncated,
    )


def _quote(key: str) -> str:
    return key.replace("\\", "\\\\").replace("'", "\\'")


def hinted_input(
    tool_name: str,
    arguments: Mapping[str, Any],
    path: str | None,
    label: str | None,
) -> ToolInput | None:
    """The input at the path the model named, or None when it names nothing usable."""
    if not path:
        return None
    try:
        tokens_value = resolve_path(arguments, path)
        normalized = normalize_path(path)
    except PathError:
        return None
    if tokens_value is None or tokens_value == "":
        return None
    value, truncated = display_value(tokens_value)
    last_key = normalized.rsplit(".", 1)[-1].split("[", 1)[0]
    return ToolInput(
        path=normalized,
        label=label or input_label(last_key, tool_name),
        value=value,
        truncated=truncated,
    )


def result_preview(
    status: ToolCallStatus,
    kind: ToolResultKind,
    result: object,
    size: int | None,
    error: str | None,
) -> str | None:
    """One deterministic line about a call's result, for when the model gave none."""
    match status:
        case ToolCallStatus.RUNNING:
            return None
        case ToolCallStatus.FAILED:
            line = (error or "Failed").strip().splitlines()[0] if error else "Failed"
            return _cut(line, _PREVIEW_CHARS)[0]
    match kind:
        case ToolResultKind.EMPTY:
            return "No results"
        case ToolResultKind.TABLE:
            rows = size if size is not None else 0
            return f"{rows} row" if rows == 1 else f"{rows} rows"
        case ToolResultKind.OBJECT:
            fields = len(result) if isinstance(result, Mapping) else 0
            return f"{fields} field" if fields == 1 else f"{fields} fields"
        case ToolResultKind.TEXT | ToolResultKind.SCALAR:
            text = result if isinstance(result, str) else orjson.dumps(result).decode()
            return _cut(" ".join(text.split()), _PREVIEW_CHARS)[0]


def result_columns(kind: ToolResultKind, result: object) -> list[str]:
    """Column names of a table result, in first-seen order."""
    if kind is not ToolResultKind.TABLE or not isinstance(result, list):
        return []
    columns: dict[str, None] = {}
    for row in result:
        if isinstance(row, Mapping):
            columns.update(dict.fromkeys(str(key) for key in row))
    return list(columns)


def tool_identity(
    tool_name: str,
    *,
    titles: Mapping[str, tuple[str | None, str | None]],
    internal_titles: Mapping[str, str],
) -> ToolIdentity:
    """A tool's kind, display name and integration.

    Args:
        tool_name: The canonical stored name.
        titles: Registry ``(default_title, display_group)`` by action name.
        internal_titles: Display titles of internal tools by name.
    """
    if tool_name.startswith(USER_MCP_PREFIX):
        parts: Sequence[str] = tool_name.split("__", 2)
        server = parts[1] if len(parts) > 1 else ""
        tool = parts[2] if len(parts) > 2 else tool_name
        return ToolIdentity(
            kind=ToolCallKind.MCP_TOOL,
            display_name=humanize(tool),
            integration=server or None,
        )
    segments = tool_name.split(".")
    if tool_name.startswith(INTERNAL_PREFIX):
        return ToolIdentity(
            kind=ToolCallKind.INTERNAL,
            display_name=internal_titles.get(tool_name) or humanize(segments[-1]),
            integration=TRACECAT_INTEGRATION,
        )
    title, group = titles.get(tool_name, (None, None))
    if group is None:
        if segments[0] == "tools" and len(segments) > 2:
            group = humanize(segments[1])
        elif segments[0] == "core":
            group = TRACECAT_INTEGRATION
    return ToolIdentity(
        kind=ToolCallKind.REGISTRY_ACTION,
        display_name=title or humanize(segments[-1]),
        integration=group,
    )


def tool_call_ref(seq: int) -> str:
    """The short id a run's call is cited by, such as ``c3``."""
    return f"{TOOL_CALL_ID_PREFIX}{seq}"


def parse_tool_call_ref(ref: object) -> int | None:
    """The sequence number a cited id names; None when it names none."""
    if isinstance(ref, bool):
        return None
    if isinstance(ref, int):
        return ref if ref > 0 else None
    if not isinstance(ref, str):
        return None
    digits = ref.strip().lower().removeprefix(TOOL_CALL_ID_PREFIX)
    if not digits.isascii() or not digits.isdigit():
        return None
    return int(digits) or None


def is_citable(tool_name: str) -> bool:
    """Whether a call of this tool can be cited as evidence for a hypothesis.

    Housekeeping is stored but never evidence: reading telemetry schemas,
    listing the run's own calls, searching past cases (leads only), and any
    action that changes the case, such as tagging it or linking a row.
    """
    if tool_name in HOUSEKEEPING_TOOLS:
        return False
    if not tool_name.startswith(CASE_ACTION_PREFIX):
        return True
    return not tool_name.removeprefix(CASE_ACTION_PREFIX).startswith(CASE_WRITE_VERBS)
