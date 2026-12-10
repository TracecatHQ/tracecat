from __future__ import annotations

import orjson
import pytest

from tracecat.sanitization import redact_sensitive_text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            '{"Authorization": "Basic synthetic-credential"}',
            '{"Authorization": "[redacted]"}',
        ),
        (
            "{'Cookie': 'session=synthetic-cookie'}",
            "{'Cookie': '[redacted]'}",
        ),
        (
            '{"Set-Cookie": "session=synthetic-cookie; HttpOnly"}',
            '{"Set-Cookie": "[redacted]"}',
        ),
    ],
)
def test_redact_sensitive_text_redacts_serialized_headers(
    text: str,
    expected: str,
) -> None:
    assert redact_sensitive_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        ("-----BEGIN PRIVATE KEY-----\nSYNTHETICBODY\n-----END PRIVATE KEY-----"),
        (
            "private_key=-----BEGIN PRIVATE KEY-----\n"
            "SYNTHETICBODY\n"
            "-----END PRIVATE KEY-----"
        ),
    ],
)
def test_redact_sensitive_text_redacts_complete_pem_blocks(text: str) -> None:
    sanitized = redact_sensitive_text(text)

    assert "SYNTHETICBODY" not in sanitized
    assert "BEGIN PRIVATE KEY" not in sanitized
    assert "END PRIVATE KEY" not in sanitized


def test_redact_sensitive_text_preserves_serialized_pem_shape() -> None:
    pem = "-----BEGIN PRIVATE KEY-----\nSYNTHETICBODY\n-----END PRIVATE KEY-----"
    serialized = orjson.dumps({"pem": pem}).decode()

    sanitized = redact_sensitive_text(serialized)

    assert orjson.loads(sanitized) == {"pem": "[redacted PEM block]"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "client tc_org_sk_synthetic_key_123456",
            "client [redacted token]",
        ),
        (
            "client tc_ws_sk_synthetic_key_123456",
            "client [redacted token]",
        ),
        (
            "client tc_scim_sk_synthetic_key_123456",
            "client [redacted token]",
        ),
        (
            "client tc_mcp_pat_synthetic_key_123456",
            "client [redacted token]",
        ),
        (
            "client Basic dXNlcjpzZWNyZXQ=",
            "client Basic [redacted]",
        ),
        (
            "client Basic dTpw",
            "client Basic [redacted]",
        ),
        (
            "client Basic OnA=",
            "client Basic [redacted]",
        ),
        (
            "client Basic Yjph",
            "client Basic [redacted]",
        ),
        (
            "client Basic ajpr",
            "client Basic [redacted]",
        ),
        (
            "client Basic dXNlcjpzZWNyZXQ=.",
            "client Basic [redacted].",
        ),
        (
            "client secret=Basic dXNlcjpwYXNz",
            "client secret=[redacted] [redacted]",
        ),
        (
            "client Basic eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.synthetic_sig",
            "client Basic [redacted token]",
        ),
        (
            "client Basic\tdXNlcjpzZWNyZXQ=",
            "client Basic\t[redacted]",
        ),
        (
            'client token="synthetic-unclosed-secret',
            'client token="[redacted]"',
        ),
        (
            'client token="synthetic-dangling-escape\\',
            'client token="[redacted]"',
        ),
        (
            "client x-tracecat-service-key: synthetic-service-secret",
            "client x-tracecat-service-key: [redacted]",
        ),
        (
            "Basic client/1.0",
            "Basic client/1.0",
        ),
        (
            "Basic auth",
            "Basic auth",
        ),
        (
            "Basic ok",
            "Basic ok",
        ),
        (
            "Basic authentication",
            "Basic authentication",
        ),
        (
            "Basic Authentication",
            "Basic Authentication",
        ),
        (
            "Basic HTTP",
            "Basic HTTP",
        ),
        (
            "client api_key=tc_sk_synthetic_key.synthetic-suffix",
            "client api_key=[redacted]",
        ),
    ],
)
def test_redact_sensitive_text_redacts_tracecat_keys_basic_and_service_key(
    text: str,
    expected: str,
) -> None:
    assert redact_sensitive_text(text) == expected


@pytest.mark.parametrize(
    ("redact_emails", "expected"),
    [
        (False, "client password=[redacted] contact ops@example.com"),
        (True, "client password=[redacted] contact [redacted email]"),
    ],
)
def test_redact_sensitive_text_redacts_email_shaped_credentials_without_suffix(
    redact_emails: bool,
    expected: str,
) -> None:
    text = "client password=ops@example.com#synthetic-suffix contact ops@example.com"

    sanitized = redact_sensitive_text(text, redact_emails=redact_emails)

    assert "synthetic-suffix" not in sanitized
    assert sanitized == expected


def test_redact_sensitive_text_redacts_pem_block_with_trailing_dashes() -> None:
    pem = (
        "-----BEGIN PRIVATE KEY-----"
        "synthetic-private-key-body"
        "-----END PRIVATE KEY-------trailing"
    )

    sanitized = redact_sensitive_text(pem)

    assert "synthetic-private-key-body" not in sanitized
    assert sanitized == "[redacted PEM block]--trailing"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "x-trace-id-eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.synthetic_sig",
            "x-trace-id-[redacted token]",
        ),
        (
            "Contact ops@example.com. or foo@bar@baz.com-extra",
            "Contact [redacted email]. or foo@[redacted email]-extra",
        ),
    ],
)
def test_redact_sensitive_text_handles_hyphen_adjacent_jwt_and_email_boundaries(
    text: str,
    expected: str,
) -> None:
    assert redact_sensitive_text(text, redact_emails=True) == expected
