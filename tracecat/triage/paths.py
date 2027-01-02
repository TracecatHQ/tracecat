"""Paths into the stored arguments and result of a tool call.

The triage agent names an argument or a result field by path; the stored
value at that path is what analysts see, never the model's retyping of it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from tracecat.triage.constants import MAX_PATH_CHARS

_PATH_TOKEN_RE = re.compile(
    r"""
    \.?(?P<key>[A-Za-z_][\w\-]*)          # .key or a leading key
    | \[(?P<index>-?\d+)\]                # [0]
    | \[(?P<quote>['"])(?P<quoted>(?:\\.|(?!(?P=quote)).)*)(?P=quote)\]   # ['a b']
    """,
    re.VERBOSE,
)
_ROOT = "$"


class PathError(ValueError):
    """A path is malformed or names nothing in the value."""


def parse_path(path: str) -> list[str | int]:
    """Split a JSONPath-like path into keys and list indexes.

    Accepts ``sql``, ``$.query.filter``, ``iocs[0]``, ``[2].src_ip`` and
    ``$['a b'].c``.

    Raises:
        PathError: The path is empty, too long or malformed.
    """
    text = path.strip()
    if not text or len(text) > MAX_PATH_CHARS:
        raise PathError("The path is empty or too long")
    if text == _ROOT:
        raise PathError("The path must name a field, not the root")
    if text.startswith((f"{_ROOT}.", f"{_ROOT}[")):
        text = text[len(_ROOT) :]
    tokens: list[str | int] = []
    position = 0
    while position < len(text):
        match = _PATH_TOKEN_RE.match(text, position)
        if match is None or match.end() == position:
            raise PathError(f"Malformed path at character {position}")
        if (key := match.group("key")) is not None:
            tokens.append(key)
        elif (index := match.group("index")) is not None:
            tokens.append(int(index))
        else:
            tokens.append(re.sub(r"\\(.)", r"\1", match.group("quoted")))
        position = match.end()
    if not tokens:
        raise PathError("The path must name a field")
    return tokens


def resolve_path(value: object, path: str) -> object:
    """The value at ``path`` inside ``value``.

    Raises:
        PathError: The path is malformed or names nothing in the value.
    """
    current = value
    for token in parse_path(path):
        match current:
            case Mapping() if isinstance(token, str) and token in current:
                current = current[token]
            case Mapping() if str(token) in current:
                current = current[str(token)]
            case list() if isinstance(token, int) and -len(current) <= token < len(
                current
            ):
                current = current[token]
            case _:
                raise PathError(f"Nothing at '{path}' (failed at '{token}')")
    return current


def normalize_path(path: str) -> str:
    """One spelling per path: ``$.a[0].b``, with odd keys quoted."""
    return render_path(parse_path(path))


def render_path(tokens: Sequence[str | int]) -> str:
    """The path of these keys and list indexes, in its one spelling."""
    rendered = _ROOT
    for token in tokens:
        if isinstance(token, int):
            rendered += f"[{token}]"
        elif re.fullmatch(r"[A-Za-z_][\w\-]*", token):
            rendered += f".{token}"
        else:
            escaped = token.replace("\\", "\\\\").replace("'", "\\'")
            rendered += f"['{escaped}']"
    return rendered
