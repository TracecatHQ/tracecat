from __future__ import annotations

import re
from ipaddress import ip_address
from typing import Literal, TypedDict

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

from tracecat import config
from tracecat.contexts import (
    RequestAuditContext,
    ctx_request_audit,
    ctx_request_service_account_id,
    ctx_request_user_id,
    ctx_role,
)
from tracecat.logger.redaction import redact_query_string, redact_url_secrets
from tracecat.sanitization import redact_sensitive_text

# === Client IP resolution === #


def _normalize_client_ip(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(ip_address(value))
    except ValueError:
        return None


def _is_trusted_proxy(value: str) -> bool:
    addr = ip_address(value)
    return any(
        addr in network for network in config.TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS
    )


def resolve_client_ip(request: Request) -> str | None:
    """Rightmost untrusted hop of X-Forwarded-For plus the socket peer.

    Each proxy appends its peer, so the chain is trustworthy only from the
    right; the leftmost entries are client-controlled. Walk right to left,
    skipping TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS hops; the first address not
    on that list is the client. A fully trusted chain (internal service
    traffic) attributes to its leftmost hop.
    """
    candidates: list[str] = []
    if forwarded_for := request.headers.get("X-Forwarded-For"):
        for entry in forwarded_for.split(","):
            if normalized := _normalize_client_ip(entry.strip()):
                candidates.append(normalized)
    if peer := _normalize_client_ip(
        request.client.host if request.client is not None else None
    ):
        candidates.append(peer)
    for candidate in reversed(candidates):
        if not _is_trusted_proxy(candidate):
            return candidate
    return candidates[0] if candidates else None


# === User-agent normalization === #

_AUDIT_CLIENT_USER_AGENT_PATTERN = re.compile(
    r"^(?P<product>TracecatClient|curl|python-httpx|Claude-Code|Codex)"
    r"/(?P<version>\d{1,4}(?:\.\d{1,4}){0,3})\b",
    re.IGNORECASE,
)
_AUDIT_CLIENT_USER_AGENT_FAMILIES = {
    "claude-code": "claude-code",
    "codex": "codex",
    "curl": "curl",
    "python-httpx": "httpx",
    "tracecatclient": "tracecat",
}
# Browser UAs hide their identity mid-string; most-specific token first
# (Edge UAs contain Chrome/, Chrome UAs contain Safari/).
_AUDIT_BROWSER_USER_AGENT_PATTERNS = (
    (
        "edge",
        re.compile(
            r"\bEdg(?:A|iOS)?/(?P<version>\d{1,4}(?:\.\d{1,4}){0,3})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "chrome",
        re.compile(
            r"\b(?:Chrome|CriOS)/(?P<version>\d{1,4}(?:\.\d{1,4}){0,3})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "firefox",
        re.compile(
            r"\b(?:Firefox|FxiOS)/(?P<version>\d{1,4}(?:\.\d{1,4}){0,3})\b",
            re.IGNORECASE,
        ),
    ),
)
_AUDIT_SAFARI_PRODUCT_PATTERN = re.compile(r"\bSafari/", re.IGNORECASE)
_AUDIT_SAFARI_VERSION_PATTERN = re.compile(
    r"\bVersion/(?P<version>\d{1,4}(?:\.\d{1,4}){0,3})\b",
    re.IGNORECASE,
)


def normalize_user_agent(value: str | None) -> str | None:
    """Return a bounded client family/version without forwarding raw metadata."""
    if not value:
        return None
    value = value[:RAW_USER_AGENT_MAX_LENGTH]
    if match := _AUDIT_CLIENT_USER_AGENT_PATTERN.match(value):
        family = _AUDIT_CLIENT_USER_AGENT_FAMILIES[match.group("product").lower()]
        return f"{family}/{match.group('version')}"
    for family, pattern in _AUDIT_BROWSER_USER_AGENT_PATTERNS:
        if match := pattern.search(value):
            return f"{family}/{match.group('version')}"
    if _AUDIT_SAFARI_PRODUCT_PATTERN.search(value) and (
        match := _AUDIT_SAFARI_VERSION_PATTERN.search(value)
    ):
        return f"safari/{match.group('version')}"
    if value.lower().startswith("mozilla/"):
        return "browser/other"
    return "other"


# === Audit context === #

RAW_USER_AGENT_MAX_LENGTH = 1024
REQUEST_PATH_MAX_LENGTH = 512


def build_request_audit_context(request: Request) -> RequestAuditContext:
    """Derive audit attribution from an HTTP request.

    Informational attribution, not a security control.
    """
    client_ip = resolve_client_ip(request)
    raw_user_agent = request.headers.get("User-Agent")
    user_agent = normalize_user_agent(raw_user_agent)
    redacted_path = redact_url_secrets(request.url.path)
    return RequestAuditContext(
        client_ip=client_ip,
        user_agent=user_agent,
        raw_user_agent=raw_user_agent[:RAW_USER_AGENT_MAX_LENGTH]
        if raw_user_agent
        else None,
        http_method=request.method.upper() if request.method else None,
        request_path=redacted_path[:REQUEST_PATH_MAX_LENGTH] if redacted_path else None,
    )


# === Request log attribution === #

_UNPRINTABLE_PATTERN = re.compile(r"[^\x20-\x7e]")
# Scrub any token after Basic or Bearer in User-Agent logs, including opaque
# tokens (e.g. `Basic sk-abc123`) that do not decode to RFC 7617 `user:pass`.
_UA_AUTH_SCHEME_PATTERN = re.compile(
    r"(?i)\b(?P<prefix>(?:Basic|Bearer)[ \t]+)"
    r"(?!\[redacted(?: token)?\](?:$|[\s,;}\)\"']))"
    r'(?:"(?:\\.|[^"\\\r\n])*(?:"|\\?(?=[\r\n]|$))'
    r"|'(?:\\.|[^'\\\r\n])*(?:'|\\?(?=[\r\n]|$))"
    r"|[^\s,;}\)\"']+)"
)
_UA_SESSION_VALUE_PATTERN = re.compile(
    r"(?i)(?P<prefix>['\"]?\b(?:session(?:[ _-]?id)?|sess|cookie)\b['\"]?\s*[:=]\s*)"
    r'(?:"(?:\\.|[^"\\\r\n])*(?:"|\\?(?=[\r\n]|$))'
    r"|'(?:\\.|[^'\\\r\n])*(?:'|\\?(?=[\r\n]|$))"
    r"|[^\s,;}\]\"']+)"
)
# The ALB adds X-Amzn-Trace-Id and writes the same Root to its access log.
_AWS_TRACE_ROOT_PATTERN = re.compile(
    r"(?:^|;)Root=(?P<root>1-[0-9a-f]{8}-[0-9a-f]{24})(?:;|$)"
)
# Cloudflare's per-request ID, also written to its HTTP request logs.
_CF_RAY_PATTERN = re.compile(r"[0-9a-f]{16}(?:-[A-Z]{3})?")

type PresentedCredential = Literal[
    "bearer", "basic", "authorization", "cookie", "service_key", "api_key"
]


class RequestLogContext(TypedDict):
    """Who sent a request and from where, for security-relevant API logs."""

    client_ip: str | None
    user_agent: str | None
    """Normalized client family/version."""
    user_agent_raw: str | None
    """User-Agent header capped at RAW_USER_AGENT_MAX_LENGTH with credentials
    scrubbed and emails retained for incident response."""
    aws_trace_id: str | None
    """Shape-validated X-Amzn-Trace-Id Root; edge join key only behind an ALB
    (which preserves a client-supplied Root)."""
    cf_ray: str | None
    """Shape-validated CF-Ray header; edge join key only behind Cloudflare."""
    credentials: list[PresentedCredential]
    """Credential kinds the request presented; never their values."""
    user_id: str | None
    service_account_id: str | None


def _log_safe_user_agent(value: str | None) -> str | None:
    if not value:
        return None
    sanitized = _UA_AUTH_SCHEME_PATTERN.sub(r"\g<prefix>[redacted]", value)
    sanitized = redact_sensitive_text(sanitized)
    sanitized = _UA_SESSION_VALUE_PATTERN.sub(r"\g<prefix>[redacted]", sanitized)
    sanitized = redact_url_secrets(sanitized)
    printable = _UNPRINTABLE_PATTERN.sub("?", sanitized)
    return printable[:RAW_USER_AGENT_MAX_LENGTH]


def _aws_trace_root(value: str | None) -> str | None:
    if not value or len(value) > 512:
        return None
    if match := _AWS_TRACE_ROOT_PATTERN.search(value):
        return match.group("root")
    return None


def _cf_ray(value: str | None) -> str | None:
    if value and _CF_RAY_PATTERN.fullmatch(value):
        return value
    return None


def _presented_credentials(request: Request) -> list[PresentedCredential]:
    credentials: list[PresentedCredential] = []
    if authorization := (request.headers.get("Authorization") or "").strip():
        match authorization.split(None, 1)[0].lower():
            case "bearer":
                credentials.append("bearer")
            case "basic":
                credentials.append("basic")
            case _:
                credentials.append("authorization")
    if (request.headers.get("Cookie") or "").strip():
        credentials.append("cookie")
    if (request.headers.get("x-tracecat-service-key") or "").strip():
        credentials.append("service_key")
    if (request.headers.get("x-tracecat-api-key") or "").strip():
        credentials.append("api_key")
    return credentials


def build_request_log_context(request: Request) -> RequestLogContext:
    """Attribute a request for warning and error logs.

    Client IP, user agent, ``aws_trace_id``, and ``cf_ray`` are header-derived
    attribution (edge IDs are only trustworthy behind ALB / Cloudflare, and ALB
    preserves client-supplied ``Root`` values). Only ``user_id`` and
    ``service_account_id`` represent verified identity, recorded once a session
    or service-account key verifies even if a later check denies the request.
    """
    audit = ctx_request_audit.get() or build_request_audit_context(request)
    role = ctx_role.get()
    if role is not None:
        user_id = role.user_id
        service_account_id = role.service_account_id
    else:
        user_id = ctx_request_user_id.get()
        service_account_id = ctx_request_service_account_id.get()
    return RequestLogContext(
        client_ip=audit.client_ip,
        user_agent=audit.user_agent,
        user_agent_raw=_log_safe_user_agent(request.headers.get("User-Agent")),
        aws_trace_id=_aws_trace_root(request.headers.get("X-Amzn-Trace-Id")),
        cf_ray=_cf_ray(request.headers.get("CF-Ray")),
        credentials=_presented_credentials(request),
        user_id=str(user_id) if user_id is not None else None,
        service_account_id=(
            str(service_account_id) if service_account_id is not None else None
        ),
    )


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        audit_context = build_request_audit_context(request)
        client_ip = audit_context.client_ip

        audit_token = ctx_request_audit.set(audit_context)
        user_token = ctx_request_user_id.set(None)
        service_account_token = ctx_request_service_account_id.set(None)

        try:
            request_logger = request.app.state.logger
            # Log the incoming request with parameters.
            request_logger.debug(
                "Incoming request",
                method=request.method,
                scheme=request.url.scheme,
                hostname=request.url.hostname,
                path=redact_url_secrets(request.url.path),
                params=redact_query_string(str(request.query_params)),
                client_ip=client_ip,
            )

            return await call_next(request)
        finally:
            ctx_request_service_account_id.reset(service_account_token)
            ctx_request_user_id.reset(user_token)
            ctx_request_audit.reset(audit_token)
