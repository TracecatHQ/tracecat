"""Citation checks for the facts the agent records.

A fact is recorded only when its citation resolves: a payload path must
exist in the case payload, and a query-result ID must have been issued to
this run. Linked-row citations are checked by ``CaseTriageService``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import orjson

from tracecat.auth.secrets import get_signing_secret

QUERY_RESULT_ID_PREFIX = "qr"
QUERY_RESULT_ID_KEY = "_result_id"
_DIGEST_HEX_CHARS = 20
_QUERY_RESULT_ID_RE = re.compile(
    rf"^{QUERY_RESULT_ID_PREFIX}_(?P<digest>[0-9a-f]{{{_DIGEST_HEX_CHARS}}})"
    r"_(?P<query>[0-9a-f]{32})_(?P<row>\d{1,6})"
    rf"_(?P<signature>[0-9a-f]{{{_DIGEST_HEX_CHARS}}})$"
)
_PATH_TOKEN_RE = re.compile(
    r"""
    \.?(?P<key>[A-Za-z_][\w\-]*)          # .key or a leading key
    | \[(?P<index>-?\d+)\]                # [0]
    | \[(?P<quote>['"])(?P<quoted>(?:\\.|(?!(?P=quote)).)*)(?P=quote)\]   # ['a b']
    """,
    re.VERBOSE,
)
_PATH_ROOTS = ("$", "payload")
_MAX_PATH_LENGTH = 512


class PayloadPathError(ValueError):
    """A payload path is malformed or does not exist in the payload."""


def parse_payload_path(path: str) -> list[str | int]:
    """Split a JSONPath-like path into keys and list indexes.

    Accepts ``$.a.b[0]``, ``payload.a.b[0]``, ``a.b[0]`` and ``$['a b'].c``.

    Raises:
        PayloadPathError: The path is empty, too long or malformed.
    """
    text = path.strip()
    if not text or len(text) > _MAX_PATH_LENGTH:
        raise PayloadPathError("The payload path is empty or too long")
    for root in _PATH_ROOTS:
        if text == root:
            raise PayloadPathError("The payload path must name a field, not the root")
        if text.startswith((f"{root}.", f"{root}[")):
            text = text[len(root) :]
            break
    tokens: list[str | int] = []
    position = 0
    while position < len(text):
        match = _PATH_TOKEN_RE.match(text, position)
        if match is None or match.end() == position:
            raise PayloadPathError(f"Malformed payload path at character {position}")
        if (key := match.group("key")) is not None:
            tokens.append(key)
        elif (index := match.group("index")) is not None:
            tokens.append(int(index))
        else:
            tokens.append(re.sub(r"\\(.)", r"\1", match.group("quoted")))
        position = match.end()
    if not tokens:
        raise PayloadPathError("The payload path must name a field")
    return tokens


def resolve_payload_path(payload: Mapping[str, Any] | None, path: str) -> object:
    """The value at ``path`` in the case payload.

    Raises:
        PayloadPathError: The path is malformed or names nothing in the payload.
    """
    current: Any = payload or {}
    for token in parse_payload_path(path):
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
                raise PayloadPathError(
                    f"The payload has nothing at '{path}' (failed at '{token}')"
                )
    return current


def normalize_payload_path(path: str) -> str:
    """One spelling per payload path, so the same evidence is counted once."""
    rendered = "$"
    for token in parse_payload_path(path):
        rendered += f"[{token}]" if isinstance(token, int) else f".{token}"
    return rendered


@dataclass(frozen=True, slots=True)
class QueryResultRef:
    """What a verified query-result ID points at."""

    query_id: uuid.UUID
    row_index: int
    citation_ref: str
    """Stored citation: the same record cited from two queries counts once."""


def _sign(session_id: uuid.UUID, message: str) -> str:
    key = get_signing_secret().encode()
    signed = f"case-triage-query-result:{session_id}:{message}".encode()
    return hmac.new(key, signed, hashlib.sha256).hexdigest()[:_DIGEST_HEX_CHARS]


def _record_digest(record: object) -> str:
    canonical = orjson.dumps(record, default=str, option=orjson.OPT_SORT_KEYS)
    return hashlib.sha256(canonical).hexdigest()[:_DIGEST_HEX_CHARS]


def query_result_id(
    session_id: uuid.UUID, query_id: uuid.UUID, row_index: int, record: object
) -> str:
    """Citable ID of one record a stored telemetry query returned to this run.

    It names the record's content, the stored query and the row's index, and
    is signed with the run's agent session, so one from another run, or one
    with any part changed, does not verify.
    """
    digest = _record_digest(record)
    body = f"{digest}_{query_id.hex}_{row_index}"
    return f"{QUERY_RESULT_ID_PREFIX}_{body}_{_sign(session_id, body)}"


def resolve_query_result(session_id: uuid.UUID, ref: str) -> QueryResultRef | None:
    """The query and row a query-result ID names, if it was issued to this run."""
    if (match := _QUERY_RESULT_ID_RE.match(ref.strip())) is None:
        return None
    digest, query, row = match.group("digest", "query", "row")
    body = f"{digest}_{query}_{row}"
    if not hmac.compare_digest(match.group("signature"), _sign(session_id, body)):
        return None
    return QueryResultRef(
        query_id=uuid.UUID(hex=query),
        row_index=int(row),
        citation_ref=(f"{QUERY_RESULT_ID_PREFIX}_{digest}_{_sign(session_id, digest)}"),
    )


def is_query_result_of_run(session_id: uuid.UUID, ref: str) -> bool:
    """Whether ``ref`` is a query-result ID issued to this run."""
    return resolve_query_result(session_id, ref) is not None


def tag_query_records(
    session_id: uuid.UUID, query_id: uuid.UUID, records: Sequence[object]
) -> list[dict[str, Any]]:
    """Attach a citable ``_result_id`` to each record of a stored query result."""
    tagged: list[dict[str, Any]] = []
    for row_index, record in enumerate(records):
        result_id = query_result_id(session_id, query_id, row_index, record)
        if isinstance(record, Mapping):
            tagged.append({QUERY_RESULT_ID_KEY: result_id, **record})
        else:
            tagged.append({QUERY_RESULT_ID_KEY: result_id, "value": record})
    return tagged
