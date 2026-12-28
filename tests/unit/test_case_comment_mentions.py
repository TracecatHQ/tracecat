import uuid

from tracecat.cases.enums import MentionTargetType
from tracecat.cases.mentions import (
    MentionToken,
    parse_mentions,
    render_mentions_as_text,
)

UNKNOWN_TARGET_TYPE_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")
MAX_LENGTH_LABEL_TARGET_ID = uuid.UUID("00000000-0000-4000-8000-000000000011")


def test_parse_accepts_label_at_max_length() -> None:
    target_id = MAX_LENGTH_LABEL_TARGET_ID
    label = "a" * 255

    assert parse_mentions(f"[@{label}](mention://agent/{target_id})") == [
        MentionToken(
            target_type=MentionTargetType.AGENT, target_id=target_id, label=label
        )
    ]


def test_render_mentions_as_text_preserves_malformed_mentions() -> None:
    content = f"Ask [@Team](mention://group/{UNKNOWN_TARGET_TYPE_ID})"

    assert render_mentions_as_text(content) == content


def test_user_mentions_parse_and_render_as_text() -> None:
    content = f"Ask [@Synthetic Analyst](mention://user/{UNKNOWN_TARGET_TYPE_ID})"

    assert parse_mentions(content) == [
        MentionToken(
            target_type=MentionTargetType.USER,
            target_id=UNKNOWN_TARGET_TYPE_ID,
            label="Synthetic Analyst",
        )
    ]
    assert render_mentions_as_text(content) == "Ask @Synthetic Analyst"
