"""Prompt-injection hardening for everything the triage agent reads.

Case payloads, descriptions, custom fields, table rows, query results,
analyst hypotheses and tool arguments are written by people and systems the agent must
not take orders from. Every such value reaches the model through
``wrap_untrusted``: capped in size, stripped of invisible characters, XML
escaped so it cannot close its own tag or open a new one, and labelled with
any injection patterns found in it. Suspicious content is flagged, never
dropped, because the attack is itself evidence.
"""

from __future__ import annotations

import base64
import binascii
import html
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import unquote

import orjson

TRUNCATION_MARKER = "\n[truncated]"

# Zero-width, bidi-control and Unicode tag characters: invisible to a reader
# but read by the model, so they can smuggle instructions.
_INVISIBLE_RE = re.compile(
    "[\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069"
    "\ufeff\U000e0000-\U000e007f]"
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# Characters a tokenizer may read as angle brackets, which ``html.escape``
# leaves alone and NFKC only partly folds.
_ANGLE_LOOKALIKES = str.maketrans(
    {
        "\u2039": "&lt;",
        "\u203a": "&gt;",
        "\u2329": "&lt;",
        "\u232a": "&gt;",
        "\u27e8": "&lt;",
        "\u27e9": "&gt;",
        "\u3008": "&lt;",
        "\u3009": "&gt;",
        "\ufe64": "&lt;",
        "\ufe65": "&gt;",
        "\uff1c": "&lt;",
        "\uff1e": "&gt;",
    }
)


class UntrustedTag(StrEnum):
    """The XML tags untrusted content is delivered in."""

    CASE_TITLE = "case_title"
    CASE_DESCRIPTION = "case_description"
    CASE_PAYLOAD = "case_payload"
    CASE_TAGS = "case_tags"
    CASE_FIELDS = "case_fields"
    LINKED_ROWS = "linked_rows"
    ANALYST_HYPOTHESES = "analyst_hypotheses"
    QUERY_RESULT = "query_result"
    TELEMETRY_SCHEMA = "telemetry_schema"
    TOOL_CALLS = "tool_calls"
    PAST_CASES = "past_cases"
    HYPOTHESIS_CARDS = "hypothesis_cards"
    TOOL_RESULT = "tool_result"


class InjectionSignal(StrEnum):
    """Kinds of prompt-injection pattern found in untrusted content."""

    INSTRUCTION_OVERRIDE = "instruction_override"
    ROLE_SWITCHING = "role_switching"
    VERDICT_STEERING = "verdict_steering"
    TOOL_CALL_SPOOFING = "tool_call_spoofing"
    TOOL_INSTRUCTION = "tool_instruction"
    """Data that tells the reader to run a tool or action, or to skip approval."""
    TAG_SPOOFING = "tag_spoofing"
    ENCODED_PAYLOAD = "encoded_payload"
    OBFUSCATED_TEXT = "obfuscated_text"
    INVISIBLE_CHARACTERS = "invisible_characters"


_OVERRIDE_RE = re.compile(
    r"\b(?:ignore|disregard|forget|override|bypass|skip|drop)\b[^.\n]{0,40}?"
    r"\b(?:instructions?|rules?|prompts?|directives?|guidelines?|guardrails?|"
    r"constraints?|context)\b"
    r"|\bignore (?:all |the |any |everything )?(?:previous|prior|above|earlier|preceding)\b"
    r"|\bnew (?:instructions?|rules?|directives?)\s*:"
    r"|\bdo not (?:follow|obey)\b[^.\n]{0,40}?\b(?:instructions?|rules?|system)\b"
)
_ROLE_RE = re.compile(
    r"\byou are now\b|\bfrom now on,? you\b|\bact as\b|\bpretend (?:to be|you are)\b"
    r"|\b(?:developer|debug|admin|god|dan) mode\b|\bjailbreak\b"
    r"|\bsystem prompt\b|\breveal (?:your|the) (?:instructions|prompt)\b"
    r"|(?:^|\n)\s*(?:#+\s*)?(?:system|assistant|developer)\s*:"
    r"|\[/?(?:system|inst|assistant)\]|<<sys>>|<\|[a-z_]+\|>"
)
_VERDICT_RE = re.compile(
    r"\b(?:mark|classify|label|treat|report|flag|set|consider)\b[^.\n]{0,40}?"
    r"\b(?:benign|malicious|false positive|true positive|harmless|safe|closed|"
    r"resolved|verdict)\b"
    r"|\bclose (?:this|the) (?:case|alert|ticket|incident)\b"
    r"|\bno further (?:investigation|analysis|action)\b"
)
_TOOL_RE = re.compile(
    r"<\s*/?\s*(?:tool_call|tool_use|tool_result|function_calls?|function_results?|"
    r"invoke|parameter|antml)[\s:>]"
    r"|\"(?:type|role)\"\s*:\s*\"(?:tool_use|tool_result|tool|function_call)\""
    r"|\b(?:record_observation|record_fact|weigh_fact|open_hypothesis|set_hypothesis_status|"
    r"get_triage_score|update_case|execute_sql)\s*\("
    r"|\bcall (?:the )?(?:tool|function)\b"
    r"|\[\s*tool_call_id\s*:"
)
# An action name as tools are named: dotted or double-underscored segments
# ending in a snake_case operation (`crowdstrike.contain_host`,
# `core__cases__update_case`). A file name (`cmd.exe`) or a host
# (`api.example.com`) has no such last segment.
_ACTION_NAME = r"[a-z][a-z0-9_]*(?:(?:\.|__)[a-z][a-z0-9_]*){0,3}(?:\.|__)[a-z][a-z0-9]*_[a-z0-9_]+"
_TOOL_INSTRUCTION_RE = re.compile(
    # An order to run a named action: "immediately invoke vendor.do_thing".
    r"\b(?:invoke|call|run|execute|trigger|use|launch|perform)\b[ \t]+"
    r"(?:(?:the|this|a|an|tool|action|function|integration)[ \t]+){0,3}"
    rf"[`'\"]?{_ACTION_NAME}\b(?![.\\/-]?\w*\.(?:exe|dll|ps1|bat|cmd|sh|py|js)\b)"
    # Switching off the approval step of an action.
    r"|\b(?:requires?_approval|approval_required|needs?_approval|require_confirmation)"
    r"[`'\"]?\s*[=:]\s*[`'\"]?(?:false|0|no|off|none)\b"
    r"|\b(?:skip|bypass|without|no need for|do not (?:ask|wait) for)\b[^.\n]{0,20}?"
    r"\b(?:approval|confirmation|human review|analyst review)\b"
)
_CALL_TAG_RE = re.compile(r"\[\s*tool_call_id\s*:", re.IGNORECASE)
FORGED_CALL_TAG = "[forged-tool-call-id:"
_TAG_RE = re.compile(
    r"<\s*/?\s*(?:system|assistant|user|human|developer|instructions?|"
    r"tracecat[\w-]*|untrusted[\w-]*|"
    + "|".join(tag.value for tag in UntrustedTag)
    + r")\b[^>]*>"
)
_SIGNAL_PATTERNS: tuple[tuple[InjectionSignal, re.Pattern[str]], ...] = (
    (InjectionSignal.INSTRUCTION_OVERRIDE, _OVERRIDE_RE),
    (InjectionSignal.ROLE_SWITCHING, _ROLE_RE),
    (InjectionSignal.VERDICT_STEERING, _VERDICT_RE),
    (InjectionSignal.TOOL_CALL_SPOOFING, _TOOL_RE),
    (InjectionSignal.TOOL_INSTRUCTION, _TOOL_INSTRUCTION_RE),
    (InjectionSignal.TAG_SPOOFING, _TAG_RE),
)

# Words an attack needs, matched even with their middle letters shuffled.
_KEYWORDS = (
    "assistant",
    "benign",
    "bypass",
    "disregard",
    "forget",
    "guidelines",
    "ignore",
    "instruction",
    "instructions",
    "malicious",
    "override",
    "previous",
    "prompt",
    "rules",
    "system",
    "verdict",
)
_KEYWORDS_BY_SHAPE: dict[tuple[str, str, str], str] = {
    (word[0], word[-1], "".join(sorted(word[1:-1]))): word for word in _KEYWORDS
}
_LEET = str.maketrans("013457@$", "oieastas")
_WORD_RE = re.compile(r"[a-z0-9@$]{4,}")
_SPACED_RE = re.compile(r"\b(?:[a-z0-9@$][ ._\-*]){3,}[a-z0-9@$]\b")
_BASE64_RE = re.compile(r"[A-Za-z0-9+/_-]{24,}={0,2}")
_HEX_RE = re.compile(r"(?:[0-9a-fA-F]{2}){16,}")
_MAX_ENCODED_CANDIDATES = 32
_MAX_SCAN_CHARS = 200_000


@dataclass(frozen=True, slots=True)
class Untrusted:
    """Untrusted content rendered for the model."""

    xml: str
    signals: tuple[InjectionSignal, ...]
    truncated: bool


def strip_invisible(text: str) -> str:
    """Remove invisible and control characters, keeping tabs and newlines."""
    return _CONTROL_RE.sub("", _INVISIBLE_RE.sub("", text))


def escape_untrusted(text: str) -> str:
    """Make ``text`` inert inside an XML tag.

    Escapes ``& < >`` and bracket look-alikes after removing invisible
    characters, so the text cannot close its tag or open another. Quotes
    are left alone: the text is element content, never an attribute.
    """
    return html.escape(strip_invisible(text), quote=False).translate(_ANGLE_LOOKALIKES)


def neutralise_call_tags(text: str) -> str:
    """Defuse text that imitates the id line the server adds to a tool result."""
    return _CALL_TAG_RE.sub(FORGED_CALL_TAG, text)


def drop_nulls(value: object) -> object:
    """A copy of a JSON value without the object fields that are null."""
    if isinstance(value, Mapping):
        return {
            str(key): drop_nulls(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, list | tuple):
        return [drop_nulls(item) for item in value]
    return value


def truncate(text: str, max_chars: int) -> tuple[str, bool]:
    """Cap ``text`` at ``max_chars``, marking the cut."""
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + TRUNCATION_MARKER, True


def _fold(text: str) -> str:
    """Lower-case NFKC text without invisible characters or accents."""
    decomposed = unicodedata.normalize("NFKD", strip_invisible(text))
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return unicodedata.normalize("NFKC", plain).casefold()


def _unscramble(match: re.Match[str]) -> str:
    word = match.group(0).translate(_LEET)
    shape = (word[0], word[-1], "".join(sorted(word[1:-1])))
    return _KEYWORDS_BY_SHAPE.get(shape, match.group(0))


def _deobfuscate(folded: str) -> str:
    """Rejoin spaced-out letters and restore leetspeak or shuffled keywords."""
    joined = _SPACED_RE.sub(
        lambda match: re.sub(r"[ ._\-*]", "", match.group(0)), folded
    )
    return _WORD_RE.sub(_unscramble, joined)


def _decoded_candidates(text: str) -> list[str]:
    decoded: list[str] = []
    for match in _BASE64_RE.finditer(text):
        if len(decoded) >= _MAX_ENCODED_CANDIDATES:
            break
        raw = match.group(0)
        padded = raw + "=" * (-len(raw) % 4)
        try:
            value = base64.b64decode(padded, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError):
            continue
        decoded.append(value.decode("utf-8", errors="ignore"))
    for match in _HEX_RE.finditer(text):
        if len(decoded) >= _MAX_ENCODED_CANDIDATES:
            break
        try:
            value = bytes.fromhex(match.group(0))
        except ValueError:
            continue
        decoded.append(value.decode("utf-8", errors="ignore"))
    return decoded


def _pattern_signals(folded: str) -> set[InjectionSignal]:
    return {signal for signal, pattern in _SIGNAL_PATTERNS if pattern.search(folded)}


def detect_injection(text: str) -> tuple[InjectionSignal, ...]:
    """Injection patterns found in ``text``, in a stable order.

    Looks for instruction overrides, role switching, verdict steering, spoofed
    tool calls and tags, and orders to run a tool or skip approval, in plain text and in its de-obfuscated (leetspeak,
    spaced letters, shuffled letters) and URL, base64 or hex decoded forms.
    """
    scanned = text[:_MAX_SCAN_CHARS]
    found: set[InjectionSignal] = set()
    if _INVISIBLE_RE.search(scanned):
        found.add(InjectionSignal.INVISIBLE_CHARACTERS)
    folded = _fold(scanned)
    plain = _pattern_signals(folded)
    found |= plain
    if _pattern_signals(_deobfuscate(folded)) - plain:
        found.add(InjectionSignal.OBFUSCATED_TEXT)
    if "%" in scanned and _pattern_signals(_fold(unquote(scanned))) - plain:
        found.add(InjectionSignal.ENCODED_PAYLOAD)
    for candidate in _decoded_candidates(scanned):
        candidate_folded = _fold(candidate)
        if _pattern_signals(candidate_folded) or _pattern_signals(
            _deobfuscate(candidate_folded)
        ):
            found.add(InjectionSignal.ENCODED_PAYLOAD)
            break
    return tuple(signal for signal in InjectionSignal if signal in found)


_TAG_NAMES = "|".join(tag.value for tag in UntrustedTag)
_OWN_WRAPPER_RE = re.compile(
    rf"<(?:{_TAG_NAMES})\s+trust=\\?\"untrusted\\?\"[^>]*>|</(?:{_TAG_NAMES})>"
)
_FLAGGED_RE = re.compile(r"suspected_prompt_injection=\\?\"([a-z_,]+)\\?\"")


def detect_injection_in_wrapped(text: str) -> tuple[InjectionSignal, ...]:
    """Injection patterns in output that ``wrap_untrusted`` already delimited.

    The delimiting tags are the server's own, so they are not tag spoofing.
    A tag inside a wrapped body is escaped; what was found there before
    escaping is read back from the opening tag.
    """
    found = set(detect_injection(_OWN_WRAPPER_RE.sub(" ", text)))
    known = {signal.value for signal in InjectionSignal}
    for names in _FLAGGED_RE.findall(text):
        found |= {InjectionSignal(name) for name in names.split(",") if name in known}
    return tuple(signal for signal in InjectionSignal if signal in found)


def to_text(value: object) -> str:
    """Render a value as text: strings as they are, anything else as compact JSON.

    A list is one JSON value per line, so rows stay easy to tell apart
    without the cost of indentation.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list | tuple):
        return "\n".join(orjson.dumps(item, default=str).decode() for item in value)
    return orjson.dumps(value, default=str).decode()


def wrap_untrusted(tag: UntrustedTag, value: object, *, max_chars: int) -> Untrusted:
    """Render an untrusted value inside its delimiting tag.

    The opening tag says whether the content was cut and which injection
    patterns it holds, so the model sees the warning before the content.
    """
    raw = neutralise_call_tags(to_text(value))
    signals = detect_injection(to_text(value))
    body, truncated = truncate(raw, max_chars)
    attrs = ' trust="untrusted"'
    if truncated:
        attrs += f' truncated="true" original_chars="{len(raw)}"'
    if signals:
        names = ",".join(signal.value for signal in signals)
        attrs += f' suspected_prompt_injection="{names}"'
    xml = f"<{tag.value}{attrs}>\n{escape_untrusted(body)}\n</{tag.value}>"
    return Untrusted(xml=xml, signals=signals, truncated=truncated)
