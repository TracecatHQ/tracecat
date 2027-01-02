"""Caps, classifies and labels the tool calls stored on a triage run.

Everything here is deterministic and knows no tool by name: it works from
the shape of the arguments and the result, so a tool never seen before is
stored and shown the same way as a built-in one.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import orjson

from tracecat.triage.constants import (
    CITABLE_BUILTIN_TOOLS,
    CITABLE_INTERNAL_TOOLS,
    INTERNAL_TOOL_PREFIX,
    KNOWLEDGE_SHOWN_KEY,
    MAX_DISPLAY_VALUE_CHARS,
    MAX_TOOL_ARGUMENTS_BYTES,
    MAX_TOOL_RESULT_BYTES,
    MAX_TOOL_RESULT_ROWS,
    MAX_TOOL_VALUE_CHARS,
    SEARCH_KNOWLEDGE_TOOL_NAME,
    TOOL_CALL_ID_PREFIX,
    WRITE_VERBS,
)
from tracecat.triage.enums import ToolCallKind, ToolCallStatus, ToolResultKind
from tracecat.triage.paths import PathError, normalize_path, parse_path, resolve_path

_ELLIPSIS = "..."
_MAX_DEPTH = 8
_MAX_OBJECT_KEYS = 200
# Each pass cuts strings and lists harder, until the value fits its budget.
_SHRINK_PASSES: tuple[tuple[int, int], ...] = (
    (MAX_TOOL_VALUE_CHARS, MAX_TOOL_RESULT_ROWS),
    (1_000, MAX_TOOL_RESULT_ROWS),
    (200, 20),
    (40, 5),
    (12, 2),
)
ARGUMENTS_PATH = "$"
ARGUMENTS_LABEL = "Arguments"
_PREVIEW_CHARS = 200

USER_MCP_PREFIX = "mcp__"
INTERNAL_PREFIX = "internal."
TRACECAT_INTEGRATION = "Tracecat"

# Argument names that usually hold what the tool was asked, most specific
# first, with the label shown next to the value.
_INPUT_LABELS: tuple[tuple[str, str], ...] = (
    # A shell call is its command, not the description the agent gave it.
    ("command", "Command"),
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


def _shrink(
    value: object,
    max_chars: int,
    depth: int = 0,
    max_items: int = MAX_TOOL_RESULT_ROWS,
) -> tuple[Any, bool]:
    """A JSON-safe copy with long strings, long lists and deep nesting cut.

    Objects keep their keys and lists their leading items in order, so a
    path into the copy names the same thing as in the original.
    """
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
            shrunk[str(key)], cut = _shrink(value[key], max_chars, depth + 1, max_items)
            truncated = truncated or cut
        return shrunk, truncated
    if isinstance(value, list | tuple):
        truncated = len(value) > max_items
        items: list[Any] = []
        for item in value[:max_items]:
            kept, cut = _shrink(item, max_chars, depth + 1, max_items)
            items.append(kept)
            truncated = truncated or cut
        return items, truncated
    return _cut(str(value), max_chars)


def _fit(value: object, max_bytes: int) -> tuple[Any, bool] | None:
    """The least-cut structured copy of ``value`` within ``max_bytes``.

    None when even the hardest cut does not fit.
    """
    for max_chars, max_items in _SHRINK_PASSES:
        shrunk, truncated = _shrink(value, max_chars, max_items=max_items)
        if _size(shrunk) <= max_bytes:
            return shrunk, truncated
    return None


def _size(value: object) -> int:
    return len(orjson.dumps(value, default=str))


def cap_arguments(arguments: Mapping[str, Any]) -> CappedArguments:
    """Cut tool arguments to the stored size, keeping their structure.

    Keys and list positions survive so an argument path still resolves;
    only values are cut, harder on each pass until the whole fits. As a
    last resort only the top-level keys are kept.
    """
    if (fitted := _fit(dict(arguments), MAX_TOOL_ARGUMENTS_BYTES)) is not None:
        return CappedArguments(value=fitted[0], truncated=fitted[1])
    keys = [str(key) for key in arguments][:_MAX_OBJECT_KEYS]
    return CappedArguments(value=dict.fromkeys(keys, _ELLIPSIS), truncated=True)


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
        case list():
            return ToolResultKind.LIST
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

    Structure is kept so paths into the result still resolve. A list keeps
    its first rows in order, so a stored row's index is its index in what
    the tool returned; a row too wide to store whole is cut field by field
    rather than dropped. Only a value that cannot be cut to size any other
    way is stored as text.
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
            room = MAX_TOOL_RESULT_BYTES - used
            if _size(item) + 1 > room:
                truncated = True
                # Always keep the first row, cut to what is left.
                if not kept and (fitted := _fit(item, room - 1)) is not None:
                    kept.append(fitted[0])
                break
            used += _size(item) + 1
            kept.append(item)
        return CappedResult(value=kept, kind=kind, truncated=truncated, size=size)
    if _size(shrunk) <= MAX_TOOL_RESULT_BYTES:
        return CappedResult(value=shrunk, kind=kind, truncated=truncated, size=size)
    if (fitted := _fit(value, MAX_TOOL_RESULT_BYTES)) is not None:
        return CappedResult(value=fitted[0], kind=kind, truncated=True, size=size)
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
    ...), then the longest string argument, then any other scalar. A call
    with only objects or flags shows all its arguments on one line, at
    path ``$``. None when the call has no arguments. A knowledge search
    shows every value it looked for, entities before terms.
    """
    if tool_name == SEARCH_KNOWLEDGE_TOOL_NAME and (
        searched := [
            item
            for key in ("entities", "terms")
            if isinstance(values := arguments.get(key), list) and _shown(values)
            for item in values
        ]
    ):
        value, truncated = display_value(searched)
        return ToolInput(
            path=ARGUMENTS_PATH,
            label="Searched for",
            value=value,
            truncated=truncated,
        )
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
        if not arguments:
            return None
        value, truncated = display_value(dict(arguments))
        return ToolInput(
            path=ARGUMENTS_PATH,
            label=ARGUMENTS_LABEL,
            value=value,
            truncated=truncated,
        )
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
    # The last key of the path, whatever its spelling: a.b, a['b.c'], a[0].
    keys = [token for token in parse_path(normalized) if isinstance(token, str)]
    last_key = keys[-1] if keys else ""
    return ToolInput(
        path=normalized,
        label=label or input_label(last_key, tool_name) or ARGUMENTS_LABEL,
        value=value,
        truncated=truncated,
    )


_EXECUTOR_PREAMBLE = re.compile(
    r"\A(?:action\.execution\.failed:\s*)?"
    r"There was an error in the executor when calling action '[^']*'\.\s*"
)
"""What the executor puts before the action's own error, with or without
the error kind in front; it says nothing about the failure, so a preview
skips it."""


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
            # The stored error is already masked.
            cause = _EXECUTOR_PREAMBLE.sub("", error or "").strip()
            line = cause.splitlines()[0] if cause else "Failed"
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
        case ToolResultKind.LIST:
            items = size if size is not None else 0
            return f"{items} item" if items == 1 else f"{items} items"
        case ToolResultKind.TEXT | ToolResultKind.SCALAR:
            text = result if isinstance(result, str) else orjson.dumps(result).decode()
            return _cut(" ".join(text.split()), _PREVIEW_CHARS)[0]


def result_columns(kind: ToolResultKind, result: object) -> list[str]:
    """Column names of a table result, in the order the tool returned them."""
    if kind is not ToolResultKind.TABLE or not isinstance(result, list):
        return []
    columns: dict[str, None] = {}
    for row in result:
        if isinstance(row, Mapping):
            columns.update(dict.fromkeys(str(key) for key in row))
    return list(columns)


def ordered_row(row: Mapping[str, Any], columns: Sequence[str]) -> dict[str, Any]:
    """A stored row with its fields in the tool's column order."""
    ordered = {column: row[column] for column in columns if column in row}
    ordered.update({key: value for key, value in row.items() if key not in ordered})
    return ordered


def ordered_rows(result: object, columns: Sequence[str]) -> object:
    """A stored table with each row's fields in the tool's column order.

    The database does not keep the key order of a stored object, so the
    order is stored apart and put back when the result is read.
    """
    if not columns or not isinstance(result, list):
        return result
    return [
        ordered_row(row, columns) if isinstance(row, Mapping) else row for row in result
    ]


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
    if is_builtin_tool(tool_name):
        return ToolIdentity(
            kind=ToolCallKind.BUILTIN, display_name=tool_name, integration=None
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


def is_builtin_tool(tool_name: str) -> bool:
    """Whether the name is a harness built-in such as ``Bash`` or ``Read``.

    Registry actions and internal tools are dotted and user MCP tools
    start with ``mcp__``; a built-in is neither.
    """
    return "." not in tool_name and not tool_name.startswith(USER_MCP_PREFIX)


def _operation(tool_name: str) -> str:
    """The last part of a tool's name: what it does, without where."""
    return tool_name.rsplit("__", 1)[-1].rsplit(".", 1)[-1].lower()


def is_citable(tool_name: str) -> bool:
    """Whether a call of this tool can be cited as evidence for a hypothesis.

    Evidence is a read of something outside the case record. Not citable:

    - triage housekeeping: the case context (its data is the alert itself;
      an entity points at the payload instead), telemetry schemas, and the
      past-case search, whose results are leads only;
    - any tool whose operation name starts with a write verb, in any
      namespace: ``core.cases.add_case_tag``, ``core.tables.insert_row``,
      a pinned ``resource.*.update_case``, a user MCP ``create_ticket``;
    - harness built-ins other than the transforms ``Bash`` and ``Grep``,
      the web reads ``WebFetch`` and ``WebSearch``, and ``Agent``, whose
      result is what a subagent reported back: reading, listing and
      writing files, loading a skill and searching for tools only move
      data around.

    A call made inside a subagent follows the same rule as the run's own.

    The rule reads the name because the registry does not say whether an
    action reads or writes.
    """
    if tool_name.startswith(INTERNAL_TOOL_PREFIX):
        return tool_name in CITABLE_INTERNAL_TOOLS
    if is_builtin_tool(tool_name):
        return tool_name in CITABLE_BUILTIN_TOOLS
    return not _operation(tool_name).startswith(WRITE_VERBS)


def shown_knowledge_entry_ids_of(calls: Sequence[Any]) -> set[uuid.UUID]:
    """Knowledge entries a run's searches showed the agent.

    Read from what each successful knowledge search stored, so an entry that
    was filtered out or cut off is not in the set.
    """
    shown: set[uuid.UUID] = set()
    for call in calls:
        if (
            call.tool_name != SEARCH_KNOWLEDGE_TOOL_NAME
            or call.status != ToolCallStatus.COMPLETED.value
            or not isinstance(call.result, Mapping)
        ):
            continue
        for item in call.result.get(KNOWLEDGE_SHOWN_KEY) or ():
            match item:
                case {"id": str(entry_id)}:
                    try:
                        shown.add(uuid.UUID(entry_id))
                    except ValueError:
                        continue
                case _:
                    continue
    return shown
