"""Shared sanitizers for text that may cross a logging boundary."""

from __future__ import annotations

import base64
import re
from collections.abc import Iterable

_URL_PATTERN = re.compile(r"\bhttps?://\S+", re.IGNORECASE)
_URL_USERINFO_PATTERN = re.compile(r"^(https?://)[^/@]*@", re.IGNORECASE)
_EMAIL_RUN_PATTERN = re.compile(r"[A-Za-z0-9._%+@-]+")
_BEARER_TOKEN_PATTERN = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_BASIC_AUTH_PATTERN = re.compile(
    r"\b((?i:Basic)[ \t]+)([A-Za-z0-9+/]{2,}={0,2})(?![A-Za-z0-9+/=])"
)
_TRACECAT_API_KEY_PATTERN = re.compile(r"\btc_(?:[a-z0-9_]*sk_|mcp_pat_)[A-Za-z0-9_-]+")
_AUTHORIZATION_VALUE_PATTERN = re.compile(r"(?im)\b(Authorization\s*:\s*)[^\r\n]+")
_COOKIE_VALUE_PATTERN = re.compile(r"(?im)\b((?:Set-)?Cookie\s*:\s*)[^\r\n]+")
_SERIALIZED_HEADER_VALUE_PATTERN = re.compile(
    r"(?im)(?P<prefix>(?P<key_quote>['\"]?)\b"
    r"(?:Authorization|(?:Set-)?Cookie)\b(?P=key_quote)\s*:\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\\r\n])*\"|'(?:\\.|[^'\\\r\n])*')"
)
_PEM_BEGIN_PATTERN = re.compile(
    r"-----BEGIN (?P<label>[A-Z0-9][A-Z0-9 ._/-]{0,63}?)-----",
    re.IGNORECASE,
)
_PEM_END_PATTERN = re.compile(
    r"-----END (?P<label>[A-Z0-9][A-Z0-9 ._/-]{0,63}?)-----",
    re.IGNORECASE,
)
_JWT_RUN_PATTERN = re.compile(r"[A-Za-z0-9_.-]+")
_SENSITIVE_VALUE_PATTERN = re.compile(
    r"(?i)(?P<prefix>['\"]?\b(?:api[ _-]?key|access[ _-]?token|refresh[ _-]?token|"
    r"id[ _-]?token|oauth[ _-]?token|client[ _-]?secret|private[ _-]?key|"
    r"secret[ _-]?key|service[ _-]?key|token|password|passwd|secret)\b['\"]?\s*[:=]\s*)"
    r"(?:"
    r'(?P<double_quoted>"(?:\\.|[^"\\\r\n])*(?:"|\\?(?=[\r\n]|$)))|'
    r"(?P<single_quoted>'(?:\\.|[^'\\\r\n])*(?:'|\\?(?=[\r\n]|$)))|"
    r"(?P<unquoted>[^\s,;}\]\"']+)"
    r")"
)


def sanitize_urls_in_text(text: str) -> str:
    """Remove userinfo, query strings, and fragments from HTTP URLs in text.

    Args:
        text: Free-form text that may contain one or more HTTP URLs.

    Returns:
        Text with URL credentials and parameters removed. Text outside URLs is
        unchanged.
    """

    def sanitize(match: re.Match[str]) -> str:
        url = _URL_USERINFO_PATTERN.sub(r"\1", match.group(0))
        return re.sub(r"[?#].*$", "", url)

    return _URL_PATTERN.sub(sanitize, text)


def redact_sensitive_text(
    text: str,
    *,
    sensitive_values: Iterable[str] = (),
    redact_emails: bool = False,
) -> str:
    """Redact common credentials and optionally email addresses from text.

    This function is a defense-in-depth filter for free-form text. It cannot
    identify an arbitrary opaque value as secret unless that value is supplied
    through ``sensitive_values``. Callers must still avoid passing raw request
    bodies, configuration values, workflow data, or other unrestricted content
    across a logging boundary.

    Args:
        text: Free-form text to sanitize.
        sensitive_values: Known secret values to replace exactly. Values shorter
            than four characters are ignored to avoid destructive overmatching.
        redact_emails: Whether to replace email-shaped values as PII.

    Returns:
        Sanitized text with recognized sensitive values replaced.
    """

    sanitized = sanitize_urls_in_text(text)
    sanitized = _redact_pem_blocks(sanitized)
    for value in sensitive_values:
        if len(value) < 4:
            continue
        sanitized = sanitized.replace(value, "[redacted]")
        sanitized_value = sanitize_urls_in_text(value)
        if sanitized_value != value:
            sanitized = sanitized.replace(sanitized_value, "[redacted]")
    sanitized = _SERIALIZED_HEADER_VALUE_PATTERN.sub(
        _redact_serialized_header_value,
        sanitized,
    )
    sanitized = _BEARER_TOKEN_PATTERN.sub(r"\1[redacted]", sanitized)
    sanitized = _AUTHORIZATION_VALUE_PATTERN.sub(r"\1[redacted]", sanitized)
    sanitized = _COOKIE_VALUE_PATTERN.sub(r"\1[redacted]", sanitized)
    sanitized = _redact_jwts(sanitized)
    # After JWT masking so `Basic <jwt>` does not strip the JWT header first,
    # and before key-value masking so `secret=Basic <b64>` redacts the token too.
    sanitized = _BASIC_AUTH_PATTERN.sub(_redact_basic_auth, sanitized)
    sanitized = _SENSITIVE_VALUE_PATTERN.sub(_redact_sensitive_value, sanitized)
    # After key-value masking, so a placeholder space cannot split a value.
    sanitized = _TRACECAT_API_KEY_PATTERN.sub("[redacted token]", sanitized)
    if redact_emails:
        sanitized = _redact_emails(sanitized)
    return sanitized


def _redact_pem_blocks(text: str) -> str:
    """Replace complete PEM blocks in O(n) time without regex backtracking."""
    if "-----" not in text:
        return text
    ends_by_label: dict[str, list[tuple[int, int]]] = {}
    for end_match in _PEM_END_PATTERN.finditer(text):
        label = end_match.group("label").upper()
        ends_by_label.setdefault(label, []).append(end_match.span())
    if not ends_by_label:
        return text
    parts: list[str] = []
    end_indices: dict[str, int] = {}
    pos = 0
    for begin_match in _PEM_BEGIN_PATTERN.finditer(text):
        if begin_match.start() < pos:
            continue
        label = begin_match.group("label").upper()
        ends = ends_by_label.get(label)
        if not ends:
            continue
        i = end_indices.get(label, 0)
        while i < len(ends) and ends[i][0] < begin_match.end():
            i += 1
        end_indices[label] = i
        if i >= len(ends):
            continue
        parts.append(text[pos : begin_match.start()])
        parts.append("[redacted PEM block]")
        pos = ends[i][1]
    if pos == 0:
        return text
    parts.append(text[pos:])
    return "".join(parts)


def _redact_jwts(text: str) -> str:
    """Redact JWT-shaped tokens in O(n) time without polynomial regexes."""
    if "eyJ" not in text:
        return text
    return _JWT_RUN_PATTERN.sub(_replace_jwt_run, text)


def _replace_jwt_run(match: re.Match[str]) -> str:
    token = match.group(0)
    if "eyJ" not in token or "." not in token:
        return token
    parts = token.split(".")
    if len(parts) < 3:
        return token
    out: list[str] = []
    i = 0
    changed = False
    while i < len(parts):
        if i + 2 < len(parts) and parts[i + 1] and parts[i + 2]:
            header = parts[i]
            prefix = ""
            matched = False
            if header.startswith("eyJ") and len(header) > 3:
                matched = True
            else:
                marker = header.find("-eyJ")
                while marker != -1:
                    if marker + 4 < len(header):
                        prefix = header[: marker + 1]
                        matched = True
                        break
                    marker = header.find("-eyJ", marker + 1)
            if matched:
                out.append(f"{prefix}[redacted token]")
                i += 3
                changed = True
                continue
        out.append(parts[i])
        i += 1
    return ".".join(out) if changed else token


def _is_word_char(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch == "_")


def _find_email_domain_end(domain: str) -> int | None:
    """Return end index of the longest valid email domain prefix, or None."""
    limit = len(domain)
    for idx, ch in enumerate(domain):
        if ch in "%+":
            limit = idx
            break
    candidate = domain[:limit]
    search_end = len(candidate)
    while True:
        dot = candidate.rfind(".", 0, search_end)
        if dot <= 0:
            return None
        tld_start = dot + 1
        tld_end = tld_start
        while (
            tld_end < len(candidate)
            and candidate[tld_end].isascii()
            and candidate[tld_end].isalpha()
        ):
            tld_end += 1
        if tld_end - tld_start >= 2 and (
            tld_end == len(domain) or not _is_word_char(domain[tld_end])
        ):
            return tld_end
        search_end = dot


def _redact_emails(text: str) -> str:
    """Redact email-shaped values in O(n) time without polynomial regexes."""
    if "@" not in text:
        return text
    return _EMAIL_RUN_PATTERN.sub(_replace_email_run, text)


def _replace_email_run(match: re.Match[str]) -> str:
    token = match.group(0)
    if "@" not in token or "." not in token:
        return token
    parts = token.split("@")
    chunks: list[str] = []
    i = 0
    changed = False
    while i < len(parts):
        if i + 1 < len(parts):
            local = parts[i]
            start = 0
            while start < len(local) and not _is_word_char(local[start]):
                start += 1
            if start < len(local):
                domain = parts[i + 1]
                domain_end = _find_email_domain_end(domain)
                if domain_end is not None:
                    prefix = local[:start]
                    suffix = domain[domain_end:]
                    chunks.append(f"{prefix}[redacted email]")
                    changed = True
                    if i + 2 < len(parts):
                        if suffix:
                            parts[i + 1] = suffix
                            i += 1
                        else:
                            chunks.append("@")
                            i += 2
                    else:
                        if suffix:
                            chunks.append(suffix)
                        i += 2
                    continue
        chunks.append(parts[i])
        if i + 1 < len(parts):
            chunks.append("@")
        i += 1
    return "".join(chunks) if changed else token


def _redact_basic_auth(match: re.Match[str]) -> str:
    """Redact RFC 7617 Basic credentials (base64 ``user:pass``) without touching prose."""
    token = match.group(2)
    if len(token) % 4 == 1:
        return match.group(0)
    padded = token + "=" * (-len(token) % 4)
    try:
        decoded = base64.b64decode(padded, validate=True)
    except ValueError:
        return match.group(0)
    if b":" not in decoded or any(b < 32 or b == 127 for b in decoded):
        return match.group(0)
    return f"{match.group(1)}[redacted]"


def _redact_serialized_header_value(match: re.Match[str]) -> str:
    """Redact a quoted header value while retaining its serialized shape."""

    value = match.group("value")
    quote = value[0]
    return f"{match.group('prefix')}{quote}[redacted]{quote}"


def _redact_sensitive_value(match: re.Match[str]) -> str:
    """Replace a key-value secret while retaining readable delimiters."""

    if match.group("double_quoted") is not None:
        redacted = '"[redacted]"'
    elif match.group("single_quoted") is not None:
        redacted = "'[redacted]'"
    else:
        redacted = "[redacted]"
    return f"{match.group('prefix')}{redacted}"
